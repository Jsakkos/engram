"""Fail a pull request that publishes a fork feature without its README bullet.

``README.md`` → ``## This fork (mliradelc/engram) vs upstream (Jsakkos/engram)`` →
``### Fork-only features`` is the only user-facing statement of what this
repository does differently from ``Jsakkos/engram``. ``CLAUDE.md`` → *Fork
divergence documentation (README)* makes a bullet there part of every feature;
this script is the CI teeth behind that rule (``ci.yml`` → ``Fork README Check``).

The gate is **derived from the ``upstream`` branch**, not from a hand-maintained
path list that rots as the fork grows:

* **fork-only path** — a changed path that does not exist in the ``upstream``
  branch at all: ``backend/app/services/encode_hook.py``, ``codec_classifier.py``,
  ``encode_library.py``, ``review_operation.py``, ``move_progress.py`` and every
  future module the fork adds.
* **fork-only env var** — a new ``ENGRAM_*`` name on an added line that the
  ``upstream`` branch never mentions. The env-var surface is how nearly every
  fork feature reaches the operator, so this catches divergences made *inside*
  an upstream file (a new branch in ``asr_provider.py``), which the path rule
  cannot see. Only paths the upstream branch also has are scanned: a name that
  appears in a fork-only file is already covered by the path rule, and scanning it
  would flag a string literal in a test or a docstring as a new feature.

Either trigger requires ``README.md`` in the same diff. The exact-string escape
hatch for genuinely internal work is a line in the PR body starting
``no README change:`` followed by the reason; the PR is then green and the reason
is on the record in the PR itself.

Exempt paths are not user-facing features: README itself, root ``*.md`` design
records (``SPEC-*.md``), ``docs/``, CI (``.github/``), repo scripts
(``scripts/``, ``backend/scripts/``) and tests.

Pure stdlib so the job runs under plain ``python3`` in CI::

    python3 backend/scripts/check_fork_readme.py --base <sha> --head <sha>
    python3 backend/scripts/check_fork_readme.py --base main --head HEAD --dry-run

``--dry-run`` prints the decision without failing (use it while curating).
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass, field

#: A PR body line that opts out of the gate for internal-only work.
OVERRIDE_PREFIX = "no README change:"

#: The file the gate demands when a fork-only trigger is present.
README_PATH = "README.md"

#: Paths that never count as a user-facing fork feature.
EXEMPT_PREFIXES = (
    README_PATH,
    ".github/",
    "docs/",
    "scripts/",
    "backend/scripts/",
    "backend/tests/",
    "frontend/e2e/",
)

#: Test files live beside the code they cover and change with it.
EXEMPT_SUFFIXES = (
    ".test.ts",
    ".test.tsx",
    ".spec.ts",
    ".spec.tsx",
)

_ENV_VAR_RE = re.compile(r"\bENGRAM_[A-Z0-9_]+\b")


@dataclass
class Decision:
    """Outcome of the gate, with the reasons a human needs to act on it."""

    ok: bool
    fork_paths: list[str] = field(default_factory=list)
    new_env_vars: list[str] = field(default_factory=list)
    readme_changed: bool = False
    override_reason: str | None = None

    def render(self) -> str:
        if self.ok:
            if self.override_reason is not None:
                return f"Fork README check: PASS — override accepted ({self.override_reason})."
            if not self.fork_paths and not self.new_env_vars:
                return "Fork README check: PASS — no fork-only surface changed."
            return (
                "Fork README check: PASS — fork-only surface changed and README.md ships with it."
            )

        lines = ["Fork README check: FAIL — this PR changes fork-only surface but not README.md."]
        if self.fork_paths:
            lines.append("")
            lines.append("Fork-only paths (absent from the `upstream` branch):")
            lines.extend(f"  - {path}" for path in self.fork_paths)
        if self.new_env_vars:
            lines.append("")
            lines.append("New `ENGRAM_*` variables the `upstream` branch never mentions:")
            lines.extend(f"  - {name}" for name in self.new_env_vars)
        lines.extend(
            [
                "",
                "Add or update one bullet under README.md → "
                "`## This fork (mliradelc/engram) vs upstream (Jsakkos/engram)` → "
                "`### Fork-only features`:",
                "user-facing prose, the env vars/flags/endpoints a reader needs, and a link to the",
                "`SPEC-*.md` that explains it. Extend an existing bullet instead of adding a",
                "near-duplicate, and delete one when upstream adopts the change.",
                "",
                f"Internal-only work: put a line starting `{OVERRIDE_PREFIX}` and the reason in the",
                "PR body — this job then passes and the reason stays on the record.",
                "Rule: CLAUDE.md → Fork divergence documentation (README).",
            ]
        )
        return "\n".join(lines)


def is_exempt(path: str) -> bool:
    """True when ``path`` is documentation, CI, tooling or a test rather than a feature."""
    if path.startswith(EXEMPT_PREFIXES):
        return True
    if path.endswith(EXEMPT_SUFFIXES) or "/__tests__/" in path:
        return True
    # Root-level markdown records (SPEC-*.md, BUILD-NOTES-*.md, CHANGELOG.md):
    # writing the design record is not publishing the feature.
    return "/" not in path and path.endswith(".md")


def fork_only_paths(changed: list[str], upstream_files: set[str]) -> list[str]:
    """Changed, non-exempt paths that the upstream branch does not contain at all."""
    return sorted(path for path in changed if not is_exempt(path) and path not in upstream_files)


def env_scan_paths(changed: list[str], upstream_files: set[str]) -> list[str]:
    """Changed paths worth scanning for new env vars.

    Only files the upstream branch also has: a fork-only file is already caught by
    the path rule, and scanning it turns string literals in tests and docstrings
    into phantom "new features".
    """
    return sorted(path for path in changed if not is_exempt(path) and path in upstream_files)


def new_env_vars(added_lines: list[str], upstream_env_names: set[str]) -> list[str]:
    """``ENGRAM_*`` names introduced by ``added_lines`` that upstream never mentions."""
    found: set[str] = set()
    for line in added_lines:
        found.update(_ENV_VAR_RE.findall(line))
    return sorted(found - upstream_env_names)


def override_reason(pr_body: str | None) -> str | None:
    """Return the reason from a ``no README change:`` line in the PR body, if any."""
    if not pr_body:
        return None
    for raw in pr_body.splitlines():
        line = raw.strip().lstrip("-*_> ").strip()
        if line.lower().startswith(OVERRIDE_PREFIX.lower()):
            reason = line[len(OVERRIDE_PREFIX) :].strip()
            return reason or "(no reason given)"
    return None


def decide(
    *,
    changed_files: list[str],
    upstream_files: set[str],
    added_lines: list[str],
    upstream_env_names: set[str],
    pr_body: str | None,
) -> Decision:
    """Apply the gate to an already-collected diff (no git access, so it is testable)."""
    paths = fork_only_paths(changed_files, upstream_files)
    env_vars = new_env_vars(added_lines, upstream_env_names)
    readme_changed = README_PATH in changed_files
    reason = override_reason(pr_body)

    if not paths and not env_vars:
        return Decision(ok=True, readme_changed=readme_changed)
    if readme_changed:
        return Decision(
            ok=True,
            fork_paths=paths,
            new_env_vars=env_vars,
            readme_changed=True,
        )
    if reason is not None:
        return Decision(
            ok=True,
            fork_paths=paths,
            new_env_vars=env_vars,
            override_reason=reason,
        )
    return Decision(ok=False, fork_paths=paths, new_env_vars=env_vars)


def _git(*args: str, cwd: str | None = None) -> str:
    result = subprocess.run(
        ("git",) + args,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed:\n{result.stderr.strip()}")
    return result.stdout


def collect(
    *, base: str, head: str, upstream: str, repo: str
) -> tuple[list[str], set[str], list[str], set[str]]:
    """Read the PR diff and the upstream baseline out of ``repo``."""
    changed = [
        line
        for line in _git("diff", "--name-only", f"{base}...{head}", cwd=repo).splitlines()
        if line
    ]
    upstream_files = set(_git("ls-tree", "-r", "--name-only", upstream, cwd=repo).splitlines())
    added_lines: list[str] = []
    scope = env_scan_paths(changed, upstream_files)
    if scope:
        diff = _git("diff", "-U0", f"{base}...{head}", "--", *scope, cwd=repo)
        added_lines = [
            line[1:]
            for line in diff.splitlines()
            if line.startswith("+") and not line.startswith("+++")
        ]
    upstream_env_names = set(
        _ENV_VAR_RE.findall(_git("grep", "-h", "-E", "ENGRAM_[A-Z0-9_]+", upstream, cwd=repo))
    )
    return changed, upstream_files, added_lines, upstream_env_names


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", required=True, help="base ref or sha (the PR's target)")
    parser.add_argument("--head", required=True, help="head ref or sha (the PR's branch)")
    parser.add_argument(
        "--upstream",
        default="origin/upstream",
        help="branch holding the unmodified upstream line (default: origin/upstream)",
    )
    parser.add_argument("--repo", default=".", help="repository to inspect (default: .)")
    parser.add_argument(
        "--pr-body",
        default=None,
        help="PR body text; defaults to the PR_BODY environment variable",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the decision but always exit 0"
    )
    args = parser.parse_args(argv)

    pr_body = args.pr_body
    if pr_body is None:
        import os

        pr_body = os.environ.get("PR_BODY")

    changed, upstream_files, added_lines, upstream_envs = collect(
        base=args.base, head=args.head, upstream=args.upstream, repo=args.repo
    )
    decision = decide(
        changed_files=changed,
        upstream_files=upstream_files,
        added_lines=added_lines,
        upstream_env_names=upstream_envs,
        pr_body=pr_body,
    )
    print(decision.render())
    if args.dry_run:
        return 0
    return 0 if decision.ok else 1


if __name__ == "__main__":
    sys.exit(main())
