"""Guard the SPEC-051 container layout: a dependencies-only image.

The image must carry the Python venv and frontend node_modules but never
Engram's own source or a compiled SPA; the source is mounted at /app and
/frontend and the entrypoint builds the SPA at start. These tests read the
Dockerfile and entrypoint as text, so they need no Docker.
"""

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
DOCKERFILE = REPO_ROOT / "Dockerfile"
ENTRYPOINT = REPO_ROOT / "docker" / "entrypoint.sh"
COMPOSE = REPO_ROOT / "docker-compose.yml"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "docker.yml"


def _instructions(text: str) -> list[str]:
    """Dockerfile instructions with comments dropped and continuations joined."""
    joined = re.sub(r"\\\n", " ", text)
    return [
        line.strip()
        for line in joined.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


@pytest.fixture(scope="module")
def dockerfile() -> list[str]:
    return _instructions(DOCKERFILE.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def entrypoint() -> str:
    return ENTRYPOINT.read_text(encoding="utf-8")


def _runtime_stage(instructions: list[str]) -> list[str]:
    starts = [i for i, line in enumerate(instructions) if line.upper().startswith("FROM ")]
    return instructions[starts[-1] :]


def test_backend_source_is_not_copied(dockerfile):
    for line in dockerfile:
        assert not re.match(r"COPY\s+(--\S+\s+)*backend/?\s+/app/?$", line), line


def test_no_static_spa_baked_into_runtime(dockerfile):
    for line in _runtime_stage(dockerfile):
        if line.upper().startswith("COPY"):
            assert "/app/app/static" not in line, line
            assert not re.search(r"\bdist\b", line), line


def test_runtime_copies_nothing_from_the_build_context_into_app(dockerfile):
    """Only the entrypoint/installer come from the context; nothing lands under /app."""
    for line in _runtime_stage(dockerfile):
        if line.upper().startswith("COPY"):
            assert not re.search(r"\s/app(/|\s|$)", line), line


def test_venv_lives_outside_the_source_mount(dockerfile):
    text = "\n".join(dockerfile)
    assert "UV_PROJECT_ENVIRONMENT=/opt/venv" in text
    assert "uv sync --frozen --no-install-project --no-dev" in text
    assert "COPY --from=backend-builder /opt/venv /opt/venv" in text
    assert re.search(r'PATH="/opt/venv/bin:', text)
    assert "/app/.venv" not in text


def test_node_and_baked_node_modules_in_runtime(dockerfile):
    runtime = "\n".join(_runtime_stage(dockerfile))
    assert "/usr/local/bin/node" in runtime
    assert "/opt/frontend/node_modules" in runtime


def test_frontend_compile_gate_is_kept_and_referenced(dockerfile):
    text = "\n".join(dockerfile)
    assert re.search(r"FROM \S+ AS frontend-check", text)
    assert "npm run build" in text
    # Referenced from the runtime stage, or BuildKit prunes the gate.
    assert "--from=frontend-check" in "\n".join(_runtime_stage(dockerfile))


def test_arm64_targetarch_guards_kept(dockerfile):
    text = "\n".join(dockerfile)
    assert "ARG TARGETARCH" in text
    assert '"$TARGETARCH" = "amd64"' in text or '"$TARGETARCH" != "amd64"' in text


def test_dockerignore_still_excludes_dev_db_and_host_node_modules():
    ignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert "backend/engram.db" in ignore
    assert "frontend/node_modules" in ignore


def test_entrypoint_fails_loudly_without_source_volume(entrypoint):
    check = entrypoint.index('if [ ! -f "${APP_DIR}/app/main.py" ]')
    block = entrypoint[check : entrypoint.index("fi\n", check)]
    assert "exit 1" in block
    assert "/app" in block
    assert 'APP_DIR="/app"' in entrypoint


def test_entrypoint_builds_spa_into_static(entrypoint):
    assert "npm run build" in entrypoint
    assert "/opt/frontend/node_modules" in entrypoint
    assert '"${APP_DIR}/app/static"' in entrypoint
    assert 'chown -R "${PUID}:${PGID}" "${APP_DIR}/app/static"' in entrypoint
    assert 'cd "${APP_DIR}"' in entrypoint


def test_entrypoint_preserves_existing_steps_in_order(entrypoint):
    markers = [
        "mkdir -p /config/.engram",
        'useradd -u "${PUID}"',
        "/usr/local/bin/install-makemkv.sh",
        "/etc/ld.so.conf.d/makemkv.conf",
        "MAKEMKV_APP_KEY",
        "grant_gid()",
        "/dev/sr[0-9]* /dev/dri/renderD[0-9]*",
        "VAProfileAV1Profile0",
        "OWNERSHIP_STAMP=",
        'app/main.py" ]',
        "npm run build",
        'exec gosu "${USER_NAME}" "$@"',
    ]
    positions = [entrypoint.index(m) for m in markers]
    assert positions == sorted(positions)
    # The source checks and SPA build come after every existing step, right
    # before the privilege drop, and gosu stays the last command.
    assert entrypoint.rstrip().endswith('exec gosu "${USER_NAME}" "$@"')


def test_compose_documents_source_mounts():
    compose = COMPOSE.read_text(encoding="utf-8")
    assert "- ./backend:/app" in compose
    assert "./frontend:/frontend" in compose
    assert "- ./config:/config" in compose


def test_workflow_smoke_mounts_source_and_pr_filter_is_dependency_only():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert '"$GITHUB_WORKSPACE/backend:/app"' in workflow
    assert "/frontend:/frontend" in workflow
    assert '- "backend/**"' not in workflow
    assert '- "frontend/**"' not in workflow
    for dep in (
        "backend/pyproject.toml",
        "backend/uv.lock",
        "frontend/package.json",
        "frontend/package-lock.json",
    ):
        assert f'- "{dep}"' in workflow
    assert "platforms: linux/amd64,linux/arm64" in workflow
    assert "MAKEMKV_DETECT_ONLY=1" in workflow
