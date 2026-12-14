# SPEC-051 — Dependencies-only image; Engram source in a mounted volume

## Goal / rationale

Today the image bakes the application itself:

```dockerfile
COPY --from=backend-builder /app/.venv /app/.venv
COPY backend/ /app/                                   # <-- Engram Python source
COPY --from=frontend-builder /build/frontend/dist /app/app/static   # <-- built SPA
```

Consequence: every edit to Engram code (`backend/app/services/encode_hook.py`,
`codec_classifier.py`, matchers, etc.) needs a full GHCR image build, push, pull and
container recreate — several minutes before it can be deployed.

Required end state (principal's words): *"only the image is built if any of the
dependencies gets updated. Engram files are in a separate volume of this image."*

- **Image** = OS, apt packages, Python virtualenv (from `backend/pyproject.toml` +
  `backend/uv.lock`), Node 24 toolchain + frontend `node_modules` (from
  `frontend/package.json` + `frontend/package-lock.json`), entrypoint and MakeMKV
  installer. No Engram Python source, no compiled SPA.
- **Volumes** = the Engram source trees, mounted from the host. Code edits land in
  the volume and take effect on container restart — no image build.
- Image rebuild is required **only** when a dependency input changes: the
  Dockerfile itself, `backend/pyproject.toml`, `backend/uv.lock`,
  `frontend/package.json`, `frontend/package-lock.json`, `docker/**`, or the
  workflows.

## Required layout

- Python venv moves from `/app/.venv` to a path outside the app mount — use
  `/opt/venv`. `PATH` must include `/opt/venv/bin`. `uv sync --frozen
  --no-install-project --no-dev` semantics stay; no unfrozen installs.
- Node 24 + npm must be available at container start so the SPA can be rebuilt
  from mounted frontend source. Install `node_modules` during the image build
  from the lockfile (e.g. into `/opt/frontend/node_modules`) so startup needs no
  network and no `npm ci`.
- Backend source volume mounts at `/app` (so `app/main.py` → `/app/app/main.py`
  and `main.py`'s `Path(__file__).parent / "static"` still resolves correctly).
- Frontend source volume mounts at `/frontend`; its `dist` is built at startup
  and copied into `/app/app/static` (chown to PUID:PGID so the unprivileged
  server can read it).
- `main.py` must NOT be changed: it already serves `app/static` relative to
  itself.

## Entrypoint behaviour (`docker/entrypoint.sh`)

Preserve **every** existing step and its order: state dirs under `/config`,
PUID/PGID user creation, first-run MakeMKV compile, makemkvcon PATH +
`ld.so.conf.d`, MAKEMKV_APP_KEY merge, `grant_gid` loop over optical and render
nodes, VA-API smoke check, ownership stamp, final `gosu` drop. Do not simplify
or remove any of them — they encode hard-won fixes.

Add, before the `gosu` exec:

1. If `/app/app/main.py` is missing, print a clear error naming the required
   source volume and exit non-zero. A missing source mount must fail loudly,
   never start a broken server.
2. If `/frontend/node_modules` is absent, symlink it to the baked
   `/opt/frontend/node_modules`.
3. `cd /frontend && npm run build`, then copy `/frontend/dist/.` into
   `/app/app/static` and chown that directory to `PUID:PGID`.
4. `cd /app` before the exec so uvicorn imports from the mounted source.

MakeMKV compatibility libraries already live in `/config/makemkv/compat` (a
persistent bind mount), not in an image layer — keep that untouched.

## CI / workflow

- `.github/workflows/docker.yml`: the smoke test runs the image **without a
  source volume**, which can no longer work. Update it to mount the checkout's
  `backend` at `/app` and `frontend` at `/frontend`, and extend its readiness
  loop enough to cover the startup SPA build.
- Narrow the `pull_request.paths` filter to dependency inputs only:
  `Dockerfile`, `.dockerignore`, `docker/**`, `backend/pyproject.toml`,
  `backend/uv.lock`, `frontend/package.json`, `frontend/package-lock.json`,
  `.github/workflows/docker.yml`. Engram source edits must no longer queue an
  image build on a PR.
- Keep the multi-arch `Push image` step and the SPEC-049 `TARGETARCH` guards in
  the Dockerfile intact. Keep the MakeMKV version-detection step.
- Keep a frontend compile check during the image build (a stage may run
  `npm run build` as a gate) but do NOT copy its `dist` into the runtime image.

## Repo compose

Update `docker-compose.yml` in the repo root to document the two source volume
mounts (`./backend:/app`, `./frontend:/frontend`) alongside the existing
`./config:/config` and media/staging mounts. Keep it illustrative; the deployed
compose lives on CT111.

## Tests / verification

- Add a small guard test under `tests/unit/` that reads the Dockerfile and
  entrypoint from the repo and asserts the invariants: no `COPY backend/ /app/`,
  no `COPY ... /app/app/static`, `/opt/venv` present, entrypoint references the
  source-volume failure check and the SPA build. Keep it independent of Docker.
- Run from the repo: `cd backend && uv sync --frozen && uv run pytest tests/unit/ -q`
  and quote the summary line. The suite is large (~5.8k tests) and has ~32 known
  cross-test event-loop failures; compare against the baseline at the current
  HEAD, do not chase pre-existing failures. Run with `env -u PYTHONPATH`.
- Also run `ruff check .` and `ruff format --check .` and report both exit codes.
- Do NOT commit until the suite and both lint gates pass.

## Hard constraints

- Commit on the current branch (`enc-01/trixie-vaapi`) with the repo-local
  identity already configured (`8040628+mliradelc@users.noreply.github.com`).
  Do not push, do not create tags, do not touch GitHub or CT111.
- Do not bake secrets, `.env`, `engram.db`, `node_modules` from the host, or app
  source into image layers. `.dockerignore` must keep excluding the dev DB.
- Do not alter encode/classifier/rip behaviour or any `ENGRAM_*` variable name.
- Do not change `backend/app/main.py`.
- Do not delete or rewrite `SPEC-050*`, `SPEC-049*`, or other existing specs.

## Report back

Quote the exact commands you ran and their summary lines, list every file you
changed, and **report anything in this spec you found to be wrong about the
code** — including wrong file paths, wrong symbol names, or a better place to
put the venv/node_modules. I wrote the paths from inspection and may have got
details wrong; read the actual files and refute the spec where it is inaccurate
before implementing.
