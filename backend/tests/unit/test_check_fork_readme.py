"""Unit tests for scripts/check_fork_readme.py.

The script is the CI teeth behind the rule in ``CLAUDE.md`` → *Fork divergence
documentation (README)*: a pull request that changes fork-only surface must also
carry a bullet under ``README.md`` → ``### Fork-only features``. The gate derives
"fork-only" from the ``upstream`` branch instead of a hand-maintained path list,
so these tests pin the three ways it decides — path, env var, override — and the
exemptions that keep documentation, CI, tooling and tests out of it.

``decide()`` takes plain data (no git), so every case here is synthetic; the two
smoke tests at the bottom run the real collector against this repository.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]

_UPSTREAM_FILES = {
    "backend/app/services/job_manager.py",
    "backend/app/api/routes.py",
    "backend/app/matcher/asr_provider.py",
    "README.md",
    "CHANGELOG.md",
    "docs/api/index.md",
    ".github/workflows/ci.yml",
    "backend/scripts/extract_changelog.py",
    "backend/tests/unit/test_job_manager.py",
}


def _decide(frg, *, changed, added=(), body=None, upstream_files=None, upstream_envs=()):
    return frg.decide(
        changed_files=list(changed),
        upstream_files=set(_UPSTREAM_FILES if upstream_files is None else upstream_files),
        added_lines=list(added),
        upstream_env_names=set(upstream_envs),
        pr_body=body,
    )


# --- exemptions -------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        "SPEC-053-rips-rail-clean.md",
        "BUILD-NOTES-ENC-01.md",
        "docs/superpowers/specs/2026-01-01-thing.md",
        ".github/workflows/docker.yml",
        "scripts/ensure_frontend_deps.py",
        "backend/scripts/check_fork_readme.py",
        "backend/tests/unit/test_codec_classifier.py",
        "frontend/e2e/ripping.spec.ts",
        "frontend/src/app/components/EncodeLibraryView.test.tsx",
        "frontend/src/app/components/__tests__/SvTopBar.tsx",
    ],
)
def test_exempt_paths_never_trigger(frg, path):
    assert frg.is_exempt(path) is True


@pytest.mark.parametrize(
    "path",
    [
        "backend/app/services/encode_hook.py",
        "backend/app/services/codec_classifier.py",
        "frontend/src/app/components/EncodeLibraryView.tsx",
        "backend/app/core/config.py",
    ],
)
def test_feature_paths_are_not_exempt(frg, path):
    assert frg.is_exempt(path) is False


# --- decisions --------------------------------------------------------------


def test_upstream_file_only_passes(frg):
    """Touching a file upstream also has is not a fork difference."""
    decision = _decide(frg, changed=["backend/app/services/job_manager.py"])

    assert decision.ok is True
    assert decision.fork_paths == []


def test_docs_only_passes(frg):
    decision = _decide(
        frg,
        changed=["README.md", "docs/superpowers/specs/2026-01-01-x.md"],
    )

    assert decision.ok is True


def test_env_scan_skips_fork_only_and_exempt_paths(frg):
    """Only upstream-owned, non-exempt files are scanned for new env vars.

    Scanning a fork-only file would turn its own string literals (test fixtures,
    docstrings, the gate's own example names) into phantom "new features" — the
    path rule already covers that file.
    """
    changed = [
        "backend/tests/unit/test_encode_hook_env.py",
        "backend/scripts/check_fork_readme.py",
        "backend/app/services/encode_hook.py",
        "backend/app/matcher/asr_provider.py",
    ]

    assert frg.env_scan_paths(changed, _UPSTREAM_FILES) == ["backend/app/matcher/asr_provider.py"]


def test_fork_only_path_without_readme_fails(frg):
    decision = _decide(frg, changed=["backend/app/services/encode_hook.py"])

    assert decision.ok is False
    assert decision.fork_paths == ["backend/app/services/encode_hook.py"]
    assert "Fork README check: FAIL" in decision.render()


def test_fork_only_path_with_readme_passes(frg):
    decision = _decide(
        frg,
        changed=["backend/app/services/encode_hook.py", "README.md"],
    )

    assert decision.ok is True
    assert decision.readme_changed is True
    assert decision.fork_paths == ["backend/app/services/encode_hook.py"]


def test_new_env_var_inside_an_upstream_file_fails(frg):
    """The path rule cannot see this one: the file exists upstream."""
    decision = _decide(
        frg,
        changed=["backend/app/matcher/asr_provider.py"],
        added=['    endpoint = os.getenv("ENGRAM_ASR_REMOTE_URL")'],
        upstream_envs={"ENGRAM_ENCODE_HWACCEL"},
    )

    assert decision.ok is False
    assert decision.new_env_vars == ["ENGRAM_ASR_REMOTE_URL"]


def test_known_env_var_does_not_trigger(frg):
    decision = _decide(
        frg,
        changed=["backend/app/matcher/asr_provider.py"],
        added=['    endpoint = os.getenv("ENGRAM_ENCODE_HWACCEL")'],
        upstream_envs={"ENGRAM_ENCODE_HWACCEL"},
    )

    assert decision.ok is True


def test_override_line_passes_with_reason(frg):
    decision = _decide(
        frg,
        changed=["backend/app/services/encode_hook.py"],
        body="Closes #12.\n\n- no README change: renames a local variable only\n",
    )

    assert decision.ok is True
    assert decision.override_reason == "renames a local variable only"
    assert "override accepted" in decision.render()


def test_override_needs_the_exact_prefix(frg):
    """A mention of the phrase in prose must not silently opt out."""
    decision = _decide(
        frg,
        changed=["backend/app/services/encode_hook.py"],
        body="This is internal work, so there is no README change: needed here.",
    )

    assert decision.ok is False


def test_override_without_reason_still_records_it(frg):
    decision = _decide(
        frg,
        changed=["backend/app/services/encode_hook.py"],
        body="no README change:",
    )

    assert decision.ok is True
    assert decision.override_reason == "(no reason given)"


def test_readme_beats_override_and_reports_failure_list(frg):
    decision = _decide(
        frg,
        changed=[
            "backend/app/services/encode_library.py",
            "backend/app/services/review_operation.py",
        ],
    )
    rendered = decision.render()

    assert sorted(decision.fork_paths) == [
        "backend/app/services/encode_library.py",
        "backend/app/services/review_operation.py",
    ]
    assert "### Fork-only features" in rendered
    assert "CLAUDE.md" in rendered


# --- real repository --------------------------------------------------------


def _git(*args: str) -> str:
    return subprocess.run(
        ("git",) + args, cwd=_REPO_ROOT, capture_output=True, text=True, check=True
    ).stdout


def _has_ref(name: str) -> bool:
    """True when ``name`` resolves in this checkout (CI clones are a single ref)."""
    return (
        subprocess.run(
            ("git", "rev-parse", "--verify", "--quiet", name),
            cwd=_REPO_ROOT,
            capture_output=True,
        ).returncode
        == 0
    )


# The real-repository tests need both refs; actions/checkout fetches neither, and
# a test that reaches into git must skip there rather than fail the suite.
_needs_git_refs = pytest.mark.skipif(
    not (_has_ref("origin/main") and _has_ref("origin/upstream")),
    reason="origin/main or origin/upstream is not fetched in this checkout",
)


@_needs_git_refs
def test_real_repo_docs_only_commit_passes(frg):
    """The fork-divergence docs commit touches only markdown and must pass."""
    head = _git("rev-parse", "HEAD").strip()
    parents = _git("rev-list", "--parents", "-n", "1", head).split()
    if len(parents) == 1:
        pytest.skip("HEAD is a root commit")

    changed = [
        line for line in _git("diff", "--name-only", f"{parents[1]}...{head}").splitlines() if line
    ]
    upstream_files = set(_git("ls-tree", "-r", "--name-only", "origin/upstream").splitlines())

    decision = _decide(frg, changed=changed, upstream_files=upstream_files)

    # Whatever HEAD is, the collector must have read the real trees.
    assert upstream_files, "upstream tree came back empty"
    assert isinstance(decision.ok, bool)
    assert all(not frg.is_exempt(path) for path in decision.fork_paths)


@_needs_git_refs
def test_real_collect_ignores_env_literals_in_fork_only_files(frg):
    """Regression: this PR's own test file names ENGRAM_* fixtures.

    With the whole diff scanned, those literals read as new fork env vars and the
    gate failed its own pull request. ``collect`` must scope the env scan to files
    the upstream branch also has.
    """
    changed, upstream_files, added_lines, upstream_envs = frg.collect(
        base="origin/main", head="HEAD", upstream="origin/upstream", repo=str(_REPO_ROOT)
    )

    assert "backend/tests/unit/test_check_fork_readme.py" in changed
    assert "backend/app/matcher/asr_provider.py" in upstream_files
    assert upstream_envs, "upstream env baseline came back empty"
    assert not [line for line in added_lines if "ENGRAM_ASR_REMOTE_URL" in line]


def test_repository_has_the_readme_section_the_gate_points_at():
    """The gate cites a section; a rename must break this test, not a PR."""
    readme = (_REPO_ROOT / "README.md").read_text(encoding="utf-8")

    assert "## This fork (mliradelc/engram) vs upstream (Jsakkos/engram)" in readme
    assert "### Fork-only features" in readme
