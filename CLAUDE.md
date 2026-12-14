# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Engram is a disc ripping and media organization tool with a reactive web dashboard. It automates the workflow from optical disc insertion to organized media library, with Human-in-the-Loop intervention for ambiguous content. Cross-platform backend (Python/FastAPI), with automatic drive detection on Windows and Linux. macOS can run the backend and dashboard but requires manual job submission (no automatic drive detection on macOS). Requires MakeMKV with a valid license.

## Important Rules

- **NEVER delete `backend/engram.db`** unless the user explicitly asks. It contains API keys and credentials that must be re-entered manually.
- **Always terminate this session's servers when work is done — and before opening a PR.** Kill the `uvicorn`/`python` (uvicorn workers) and `makemkvcon` processes you started; orphans cause duplicate jobs and MakeMKV drive conflicts. If you're the only running session, killing them all is fine; if other sessions are live, scope the kill to **your own ports** so you don't take down a sibling (see "Parallel sessions / worktree isolation"). Never use `--reload` — it spawns a child process with its own drive sentinel, creating duplicate disc events.

## Repository Organization

Keep the repo root clean. Where things belong:

- **Dated working docs** (plans, specs, reviews) → `docs/superpowers/{plans,specs,reviews}/` named `YYYY-MM-DD-kebab-title.md`. Review screenshots go in `docs/superpowers/reviews/assets/`.
- **Committed UI screenshots** → `docs/screenshots/` (user-facing, numbered) and `docs/design_handoff_synapse/screenshots/` (design handoff). The brand-system handoff lives at `docs/design_handoff_brand/`; screen-level UI direction at `docs/design_handoff_synapse/`.
- **Design explorations / brainstorm HTML** kept for reference → `docs/design_handoff_synapse/explorations/`.
- **Local-only debug screenshots & one-off build artifacts** → gitignored `artifacts/` (never the repo root). The root `/*.png` glob and `artifacts/` are gitignored to keep stray captures out of git.
- **Brand raster assets** are generated, not hand-placed → `frontend/public/brand/` via `npm run brand:export` from SVG sources in `frontend/public/brand/sources/`.

## Fork divergence documentation (README)

Upstream's README describes upstream behaviour. `README.md` → `## This fork (mliradelc/engram) vs upstream (Jsakkos/engram)` → `### Fork-only features` is the fork's **only** user-facing statement of what this repository does differently, so it is part of the feature, not release paperwork: a reader must be able to tell what changed here without diffing two trees. Treat an undocumented fork difference as an unfinished feature, and a stale bullet (still claiming a difference upstream has since adopted, or a file that moved) as a defect.

**The step — every feature, not only at release time.** Before pushing a `feat/*` / `enc-01/*` branch whose change alters fork behaviour, before opening the PR, and before cutting a `v*-fork.N` tag:

1. **Decide whether it is a fork difference.** It is one when an upstream user would notice: a new or changed env var/flag, API endpoint or payload, UI surface, encode/rip decision, CLI, container or dependency shape, platform requirement, or a deliberate divergence kept across upstream merges. Pure refactors, test-only work and internal docs are *not* — then write `no README change: internal only` in the PR body instead of inventing a bullet.
2. **Add or update exactly one bullet** under `### Fork-only features`, in user-facing prose (what the operator gets, not which files changed). Name the env vars, flags, endpoints and limits a reader needs, and link the `SPEC-*.md` record that explains the design.
3. **Extend the existing bullet** rather than appending a near-duplicate when the change builds on something already listed (codec classifier/encode hook, hardware AV1, staging/publish controls, review Process).
4. **Amend or delete** a bullet when the fork change is withdrawn or upstream ships it — the section must never claim a difference that no longer exists.
5. **Keep `### Branches and tags` true**: fork releases are `v<version>-fork.N` tags, plain `vX.Y.Z` tags are upstream, and only a `v*` tag publishes an image.
6. **Check the sentence against the diff before you commit** — run `git diff --stat` and confirm every user-visible change in it is either documented or explicitly internal.

The bullet ships in the same PR as the code. If you find a fork feature already merged without its bullet, fix the README in the next PR you touch rather than leaving the gap; say so in the PR body so the omission is visible in review.

**CI enforces the trigger, not the prose.** The `Fork README Check` job (`ci.yml`) derives "fork-only" from the `upstream` branch rather than a maintained list: a changed path that branch does not contain at all (`backend/app/services/encode_hook.py`, `codec_classifier.py`, `encode_library.py`, `review_operation.py`, `move_progress.py`, and every future module the fork adds), or a new `ENGRAM_*` name it never mentions, fails the PR unless `README.md` changes too. Docs, root `*.md` records, `.github/`, scripts and tests are exempt. Internal-only work passes by putting a line starting `no README change:` and the reason in the PR body — the reason then sits in the PR instead of in a silent bypass. Run it before pushing: `python3 backend/scripts/check_fork_readme.py --base origin/main --head HEAD --dry-run`.

## Commands

### Both dev servers (from repo root)

```bash
uvx honcho start   # Runs the root Procfile: uv sync + npm ci (if lockfile changed), backend with DEBUG=true + Vite
```

`VITE_BACKEND_PORT` sets the backend `--port` AND the Vite proxy target; `VITE_PORT` the Vite port;
`DEBUG=false` disables simulation. Ctrl+C stops both. Needs `sh` (macOS/Linux/WSL/Git Bash).

### Backend (from `backend/`)

```bash
uv sync                        # Install/sync dependencies
uv run uvicorn app.main:app    # Start dev server (port 8000)
uv run pytest                         # Run all tests
uv run pytest test_file.py::test_name # Run a single test
uv run ruff check .                   # Lint
uv run ruff format .                  # Format
```

### Frontend (from `frontend/`)

```bash
npm install          # Install dependencies
npm run dev          # Start Vite dev server (port 5173)
npm run build        # TypeScript check + production build
npm run lint         # ESLint
npm run test:unit    # Vitest + Testing Library unit tests (colocated *.test.tsx)
npm run test:e2e     # Run Playwright E2E tests
npm run test:e2e:ui  # Run E2E tests with interactive UI
npm run brand:export # Regenerate favicons + .ico/.icns from SVG sources
```

### Parallel sessions / worktree isolation

Running two Claude/dev sessions at once (e.g. two `.claude/worktrees/*`) collides on the
default **ports** (backend `8000`, Vite `5173`) and on any **shared database**. Give each
session its own ports + DB:

| Knob | Env var | Default | Notes |
|------|---------|---------|-------|
| Backend DB | `DATABASE_URL` | `sqlite+aiosqlite:///./engram.db` | Read at import (`database.py`). Each worktree's relative `./engram.db` is already distinct — only override if you pointed it at a **shared/real** DB. Never let two live sessions share one DB file. |
| Backend port | uvicorn `--port` flag | `8000` | **`PORT`/`HOST` env vars are ignored** by `uvicorn app.main:app` (only honored by `python -m app.main`). Use the CLI flag. |
| Frontend port | `VITE_PORT` | `5173` | Vite dev server. |
| Proxy target | `VITE_BACKEND_PORT` | `8000` | **Must equal the backend `--port`** or `/api` + `/ws` 502. |

Second stack (PowerShell), backend from `backend/`, frontend from `frontend/`:

```powershell
# backend  (distinct DB + port)
$env:DATABASE_URL = "sqlite+aiosqlite:///./engram-b.db"
uv run uvicorn app.main:app --port 8100

# frontend (distinct port; proxy points at the backend above)
$env:VITE_PORT = "5273"; $env:VITE_BACKEND_PORT = "8100"; npm run dev
```

bash equivalent: `DATABASE_URL=sqlite+aiosqlite:///./engram-b.db uv run uvicorn app.main:app --port 8100`
and `VITE_PORT=5273 VITE_BACKEND_PORT=8100 npm run dev`.

**Drive sentinel is per-backend and unconditional** (`job_manager.start()` → `_drive_monitor.start()`):
every backend polls the physical optical drive. Two live backends → duplicate disc events +
`makemkvcon` conflicts. For parallel work use **simulation** (`DEBUG=true` + `/api/simulate/*`),
never two backends against a real inserted disc. Real-disc testing = exactly one backend.

**Clean up before the PR.** When the work is done, stop the servers this session started —
scoped by port so a sibling session keeps running:

```powershell
# Stop THIS session's backend + frontend by port (use the ports you launched on)
Get-NetTCPConnection -LocalPort 8100,5273 -State Listen -ErrorAction SilentlyContinue |
  Select-Object -ExpandProperty OwningProcess -Unique |
  ForEach-Object { Stop-Process -Id $_ -Force }
```

If you're the only session (e.g. single real-disc backend), the global kill from **Important
Rules** — all `uvicorn`/`python`/`makemkvcon` — is equivalent and also sweeps orphaned
`makemkvcon` children.

### Simulation (requires backend running with DEBUG=true)

```bash
# Simulate TV disc insertion with auto-ripping
curl -X POST localhost:8000/api/simulate/insert-disc \
  -H "Content-Type: application/json" \
  -d '{"volume_label":"ARRESTED_DEVELOPMENT_S1D1","content_type":"tv","simulate_ripping":true}'

# Simulate movie disc
curl -X POST localhost:8000/api/simulate/insert-disc \
  -H "Content-Type: application/json" \
  -d '{"volume_label":"INCEPTION_2010","content_type":"movie","simulate_ripping":true}'

# Simulate disc removal
curl -X POST "localhost:8000/api/simulate/remove-disc?drive_id=E%3A"

# Manually advance a job to its next state (bypasses state machine callbacks)
curl -X POST localhost:8000/api/simulate/advance-job/1

# Advance a job via the state machine (fires terminal callbacks e.g. Discord notifications)
curl -X POST localhost:8000/api/simulate/step-job/1

# Transition a job directly to FAILED (fires terminal callbacks e.g. Discord notifications)
curl -X POST "localhost:8000/api/simulate/fail-job/1?reason=disc+unreadable"

# Reset all jobs (useful for test cleanup)
curl -X DELETE localhost:8000/api/simulate/reset-all-jobs

# Insert disc from staging directory
curl -X POST localhost:8000/api/simulate/insert-disc-from-staging
```

## Architecture

**Hub-and-Spoke** design: Python backend hub with modular "spoke" components.

### Backend (`backend/app/`)

- **Entry point**: `main.py` — FastAPI app with lifespan management, CORS for Vite dev server, WebSocket endpoint at `/ws`
- **Config**: `config.py` — Pydantic Settings for server-level overrides (host, port, debug). No `.env` file required — all fields have defaults
- **Database**: `database.py` — Async SQLite via SQLModel + aiosqlite. Tables auto-created on startup. Alembic for versioned migrations; `app_config` data preserved via backup/restore

### Core Modules (`backend/app/core/`)

Each module maps to a stage in the disc processing pipeline:

1. **Sentinel** (`sentinel.py`) — Drive monitor (`DriveMonitor` class). Polls optical drives (Windows via ctypes/kernel32; Linux via sysfs + ioctl). Fires async callbacks on disc insert/remove events.
2. **Analyst** (`analyst.py`) — Disc classification. Heuristic-based TV vs Movie detection (cluster analysis of title durations). Outputs `DiscAnalysisResult` with content type, confidence score, and whether review is needed.
3. **Extractor** (`extractor.py`) — MakeMKV CLI wrapper. Async subprocess management for `makemkvcon` scanning and ripping. Emits `RipProgress` callbacks.
4. **Curator** (`curator.py`) — Episode matching via audio fingerprinting. Classifies matches into high-confidence (auto-organize) and needs-review buckets.
5. **Organizer** (`organizer.py`) — File organization. Moves from staging to library with naming conventions: `Movies/Name (Year)/Name (Year).mkv` and `TV/Show/Season XX/Show - SXXEXX.mkv`.
6. **TMDB Classifier** (`tmdb_classifier.py`) — TMDB-based content type classification. Provides strong signals for TV vs Movie detection beyond the heuristic-based Analyst.
7. **Errors** (`errors.py`) — Custom exception hierarchy (`EngramError` base, with `MakeMKVError`, `MatchingError`, `ConfigurationError`, `OrganizationError`, `SubtitleError`, `DatabaseError`). Includes `@handle_errors` decorator for standardized error handling.
8. **Logging** (`logging.py`) — Centralized logging configuration. Lines carry a `job=<id>` tag (`job=-` when outside a job). Per-job coroutines run inside `logger.contextualize(job_id=...)` via `app/core/log_context.py` (`with_job_log_context` wraps top-level task spawns in `job_manager.py`/`simulation_service.py`; `match_single_file` self-tags); nested `create_task`s inherit the tag. The diagnostics bundle greps the `job=<id>` token. **Caveat:** jobs logged before job tagging existed have no tagged lines, so their bundle falls back to the global ERROR/CRITICAL tail. Long-lived `provider_scheduler` worker threads log `job=-` (accepted gap).

### Orchestration (`backend/app/services/`)

- **JobManager** (`job_manager.py`) — Orchestrator. Wires coordinators together, manages job lifecycle, handles drive events, and coordinates ripping.
- **IdentificationCoordinator** (`identification_coordinator.py`) — Disc scanning, DiscDB/TMDB/AI lookup, classification pipeline.
- **MatchingCoordinator** (`matching_coordinator.py`) — Episode matching, subtitle download, file readiness, DiscDB assignment, extras handling. Owns per-job caches.
- **FinalizationCoordinator** (`finalization_coordinator.py`) — Conflict resolution, file organization, review workflow, job completion.
- **CleanupService** (`cleanup_service.py`) — Staging directory cleanup, timed cleanup, TheDiscDB auto-export.
- **SimulationService** (`simulation_service.py`) — All simulation methods for E2E testing (DEBUG only).
- **JobStateMachine** (`job_state_machine.py`) — Explicit state machine implementation: `IDLE → IDENTIFYING → RIPPING → MATCHING → ORGANIZING → COMPLETED`, with `REVIEW_NEEDED` and `FAILED` branching.
- **EventBroadcaster** (`event_broadcaster.py`) — Abstraction layer for broadcasting events to WebSocket clients. Wraps `ConnectionManager` with typed methods for each event type.
- **ConfigService** (`config_service.py`) — Configuration service with helper functions for loading and updating config. Caches sync engine.

### Data Models (`backend/app/models/`)

- **DiscJob** — Central state machine with `JobState` enum (idle, identifying, review_needed, ripping, matching, organizing, completed, failed) and `ContentType` enum (tv, movie, unknown). Key fields: `cleared_at` (soft-delete from dashboard, does NOT affect history visibility), `completed_at` (auto-set on terminal state), `content_hash` (TheDiscDB fingerprint), `discdb_mappings_json` (persisted title mappings)
- **DiscTitle** — Individual title/track on a disc, linked to a job. Stores match results (episode code, confidence) and `TitleState`
- **AppConfig** — Persisted application configuration. Subtitle cache defaults to `~/.engram/cache`

### Matcher (`backend/app/matcher/`)

Integrated from standalone `mkv-episode-matcher` project. Flattened directory structure (as of v0.2.0):

- **Top-level modules**: `asr_provider.py` (speech recognition), `subtitle_provider.py` (subtitle matching), `models.py`, `config_manager.py`, `model_registry.py`, `srt_utils.py`, `tmdb_client.py`, `episode_identification.py`
- **Core**: `core/engine.py` and `core/matcher.py` — matching engine logic
- **Subtitle sources**: `addic7ed_client.py`, `tvsubtitles_client.py`, `subtitle_utils.py`
- **Provider scheduler**: `provider_scheduler.py` — threaded fan-out across subtitle providers
- **Persistent caches** (`~/.engram/cache/tmdb_cache.sqlite`): `tmdb_persistent_cache.py` (TMDB metadata), `coverage_tracker.py` (per-season low-coverage skip list)
- Uses faster-whisper/onnxruntime for ASR

### API (`backend/app/api/`)

- `routes.py` — REST endpoints under `/api` prefix (job CRUD, review actions, config, simulation, staging management, job history with `GET /api/jobs/history`, job detail with `GET /api/jobs/{job_id}/detail`, stats with `GET /api/jobs/stats`, diagnostics with `GET /api/diagnostics/report` and a downloadable per-job diagnostic `.zip` at `GET /api/diagnostics/report/{job_id}/bundle` — report.md + job-detail.json + job-tagged logs + raw MakeMKV scan/rip logs + subtitle cache/coverage, all sanitized via `_sanitize_obj`/`_sanitize_line`. Job-detail assembly is shared via `build_job_detail`; env/markdown via `_collect_environment`/`_build_markdown_summary`. External-player handoff for manual review at `GET /api/jobs/{job_id}/titles/{title_id}/media` + `.../playlist.m3u`, both gated by `require_localhost_or_lan`)
- `validation.py` — Tool validation endpoints (`POST /api/validate/makemkv`, `POST /api/validate/ffmpeg`, `GET /api/detect-tools`)
- `test_routes.py` — Standalone testing endpoints for subtitle download, transcription, matching
- `websocket.py` — `ConnectionManager` singleton for broadcasting real-time updates to all connected clients

### Frontend (`frontend/src/`)

React 19 + TypeScript + Vite SPA. Vite proxies `/api` and `/ws` to backend at localhost:8000.

**Key libraries**: React Router v7, Framer Motion, Tailwind CSS v4, Radix UI primitives (tooltip, select).

- **Dashboard** (`app/App.tsx`) — Filterable job card list (Active, Done, All) with `DiscCard` components showing content type badges, progress bars, speed/ETA, track counts, subtitle indicators, expandable track lists, and cancel buttons. Built on the **Synapse v2 brand system** (`docs/design_handoff_brand/`) — three-arc mark + horizontal read-line, cyan + magenta accents, JetBrains Mono telemetry, sharp 90° panels with corner ticks. Brand primitives live under `frontend/src/app/components/synapse/` (`SvMark`, `Wordmark`, `Lockup*`, `AppIcon`, `Splash`, `SvPanel`) and the 30 custom icons under `frontend/src/app/components/icons/` (`Ico*`). Developer reference: `docs/development/brand.md`.
- **DiscCard** (`app/components/DiscCard.tsx`) — Main job display component with subcomponents: `DiscCard/MediaTypeBadge`, `DiscCard/DiscMetadata`, `DiscCard/ActionButtons`, `DiscCard/hooks/usePosterImage`
- **Supporting components**: `StateIndicator`, `TrackGrid`, `MatchingVisualizer`; Synapse primitives such as `SvProgressBar` live in `app/components/synapse/`
- **ReviewQueue** (`components/ReviewQueue.tsx`) — Human-in-the-Loop UI; its parts live in `components/ReviewQueue/` (track list, inspector, identity gate, season roster, ordering selector, external-player controls)
- **ConfigWizard** (`components/ConfigWizard.tsx`) — First-run setup and settings modal for library paths, MakeMKV license, TMDB Read Access Token, preferences
- **HistoryPage** (`components/HistoryPage.tsx`) — All completed/failed jobs with stats dashboard, filterable table, and slide-out detail panel showing error messages, processing timeline, classification details, TheDiscDB metadata, and per-track breakdown. Deep-linkable via `/history/:jobId`
- **NamePromptModal** (`components/NamePromptModal.tsx`) — Modal for unreadable disc labels
- **Hooks**: `useDiscFilters` (job filtering/transformation), `useJobManagement` (job lifecycle + WebSocket), `useWebSocket` (connection management)

### E2E Tests (`frontend/e2e/`)

Playwright-based E2E tests that use simulation endpoints to test the full UI workflow without physical discs. Test scenarios include disc flow, progress display, review flow, error recovery, visual verification, realistic disc scenarios, and screenshot capture.

### Discord support bot (`bot/`)

Separate `uv` project (never imports `backend/`), deployed with Docker from `deploy/discord-bot/`. Claude Haiku 5.5 answers from the user-facing docs (fetched from `main`, sent whole as one cached system block) and drafts GitHub issues; **filing only happens when a person presses the draft's button**, in bot code, never as a model tool. Anything published to GitHub goes through `bot/engram_bot/sanitize.py` (defuses `@` mentions incl. `@claude`, escapes HTML). Docs pages the bot loads are `BOT_DOCS_INCLUDE` globs in `config.py`; moving or renaming user-facing docs may need that list updated. The bot parses the diagnostics `.zip` (`bot/engram_bot/diagnostics.py`), keying on `report.md`'s `**Engram version**:` lines and `### Job Context` entries; changing `_build_markdown_summary`'s format means updating that parser and the fixture in `bot/tests/test_diagnostics.py`. After filing, the bot polls GitHub (`followup.py`) to post issue closes, releases and relayed maintainer comments back into the thread; replies go to GitHub only through the reporter's **Reply on GitHub** form. Commands from `bot/`: `uv sync`, `uv run pytest`, `uv run ruff check .`. Setup: `bot/README.md`; design: `docs/superpowers/specs/2026-10-11-discord-support-bot-design.md`.

## Key Patterns

- **Async everywhere**: Backend uses async SQLAlchemy sessions, asyncio tasks for background jobs, and async subprocess for MakeMKV CLI calls
- **Singleton services**: `job_manager`, `ws_manager`, `curator`, `movie_organizer`, `tv_organizer` are module-level singletons
- **State machine driven**: All job lifecycle is tracked through `JobState` transitions persisted in SQLite
- **Subtitle coordination**: Subtitle download runs in background during ripping; matching awaits `asyncio.Event` before proceeding
- **Simulation endpoints**: `POST /api/simulate/insert-disc`, `POST /api/simulate/remove-disc`, `POST /api/simulate/advance-job/{id}`, `DELETE /api/simulate/reset-all-jobs` — only available when `DEBUG=true`
- **Custom error hierarchy**: All domain errors extend `EngramError` with typed subclasses. Use `@handle_errors` decorator for standardized error handling in services.
- **Ruff config**: Line length 100, target Python 3.11, rules E/F/I/UP/B, double quotes
- **Tailwind v4**: Uses `@theme inline` blocks in CSS for custom colors (including custom `magenta` palette), not `tailwind.config.js`. No PostCSS config — uses `@tailwindcss/vite` plugin directly.
- **Database migration**: Alembic with async SQLModel metadata. `render_as_batch=True` for SQLite. Existing databases auto-stamped at head on first startup. `app_config` always preserves data via backup/restore (independent of Alembic).
- **DiscDB mapping persistence**: `discdb_mappings_json` column on `DiscJob` stores serialized `DiscDbTitleMapping` list. Persisted during identification, restored from DB on server startup via `_restore_discdb_mappings()`. A mapping's `index` is THIS scan's title index: `classify_from_discdb` re-binds TheDiscDB's titles through `bind_mappings_to_scan` (source file, duration, exact size), because TheDiscDB's index is its contributor's MakeMKV numbering and shifts with the minimum title length (#912). Unbindable titles are dropped, never guessed.
- **CI setup** (`ci.yml`): backend jobs share `.github/actions/setup-backend` (uv, Python, apt
  via `cache-apt-pkgs-action`, `uv sync`); uv is pinned by each workflow's `UV_VERSION` env,
  which Renovate bumps through its `# renovate:` comment. E2E runs in the
  `mcr.microsoft.com/playwright:vX.Y.Z-noble` container, whose tag must equal `@playwright/test`
  (pinned exactly in `frontend/package.json`; Renovate moves both in the `frontend-testing`
  group, and a CI step fails clearly if they drift). The dependency-resolution matrix and the
  frozen build are path-filtered by `detect-release`; a weekly scheduled run turns every filter
  off. Every job has a `timeout-minutes`, and the Workflow Lint job runs actionlint + shellcheck
  over all workflows (config: `.github/actionlint.yaml`). Renovate is the only dependency bot.
- **All-extras TV discs are held, not filed**: `check_job_completion` routes a TV disc whose
  every track was classified as an extra to REVIEW_NEEDED rather than filing the lot into
  `Extras/` and reporting success. "Nothing here is an episode" is far more often a failed
  match than a genuine bonus disc, and the mis-file is invisible until someone browses the
  library. Independent of `always_review` — this is the floor, not the override.
- **Movie bonus discs are held too (#813).** `select_movie_main_feature` returns
  `no_feature` (review, nothing tagged as an extra) when even the longest title is far
  short of the TMDB runtime, instead of filing a featurette as the movie. The review's
  way out is `POST /api/jobs/{id}/review/file-as-extras` (`file_movie_as_extras`), which
  files every kept title under `Movies/Name (Year)/Extras/`. The organizer files exactly
  the title the job selected (never "the largest MKV"), and extras numbering continues
  past ones already in the folder (`_move_extras`), so a second disc never overwrites.
- **MakeMKV output names are not always `*_tNN.mkv` (#958).** The name comes from MakeMKV's
  user-editable template, so a title can be `B1.mkv` (no number) or a bare `t00.mkv`. The
  scan's TINFO attr 27 is stored as `DiscTitle.suggested_filename`; anything that maps a
  staging file to a title goes through `ripping_helpers.title_owns_output` /
  `find_title_output`, never a `*_t{NN}.mkv` glob.
- **Episode codes are multi-episode capable**: `app/core/episode_codes.py` owns parsing and
  canonicalization. One track can hold several TMDB episodes (`S01E01-E03`) — real for
  segment-format shows, where TMDB numbers ~7min segments and the DVD carries the assembled
  ~22min block. Anything reading `matched_episode` must go through `parse_episode_code` /
  `episode_parts` rather than a local `S(\d+)E(\d+)`, which would silently truncate a combined
  code to its first episode. `organize_tv_episode` names the file with the Plex/Jellyfin range
  form; roster coverage counts the track against every episode it claims. The DiscDB export
  publishes the range form too (`"1-2"`), which is TheDiscDB's own convention for a combined
  title — not the first episode alone.
- **Half-hour packs are translated, not trusted (#760)**: the subtitle pack numbers
  segment-format seasons by broadcast half-hour (IMDb/OpenSubtitles numbering) under TMDB-looking
  codes, so pack `S02E06` can be TMDB `S02E11-E12`. Such seasons carry `scheme: "divergent"` and,
  when the builder could derive one, a `crosswalk` (corpus code to TMDB code) in the manifest
  marker; derivation lives in `app/matcher/numbering_crosswalk.py` (release-title anchors that
  must be unanimous across a feature's uploads, plus TMDB air-date gap fill). Every reader of
  precomputed codes goes through `translate_codes` (`precomputed_episode_codes`,
  `_load_precomputed_season`), which drops unmapped references; `stamp_numbering` then records
  `tmdb_aired` + `numbering_crosswalk`. The scheme stays `divergent` so older clients are
  unaffected (no `CACHE_FORMAT_VERSION` bump). **`divergent` is not "half-hour numbered"**: an
  ordinary season the pack is merely missing episodes of is divergent too, and its codes are
  real TMDB coordinates. Everything half-hour specific keys on the builder's explicit
  `segmented: true` (`is_segmented_season`: most air-date groups hold 2+ episodes of at most
  15 minutes; read through `is_segmented_marker`): crosswalk derivation, no gap-healing or
  scraped-SRT grafting, the `numbering_divergent` review hold, and refusing fingerprint
  contributions. Packs published before the flag existed get none of it.
  Spec: `docs/superpowers/specs/2026-10-20-multipart-episode-matching-design.md`.
- **A job's episode numbering is a value: `DiscJob.episode_namespace` (`tmdb` | `tvdb`).**
  TMDB aired order is the identity unless a job opts into TheTVDB official order (per show,
  via the review-page suggestion when the two catalogues disagree, e.g. Justice League S1:
  24 vs 26). Under `tvdb`, `matched_episode`, references, the review roster and filenames
  are TVDB-numbered. The namespace is decided in `MatchingCoordinator.download_subtitles`;
  the STORED value rides in a ContextVar (`app/core/episode_namespace.py`), bound there and
  in `download_subtitles_all_seasons`, the match path, and the roster, manual-subtitle
  and LLM routes. The match path binds AFTER the subtitle-ready wait
  (`_run_match_single_file`), not at task entry: imports and `rerun_matching` dispatch
  matches before the decision commits, so binding earlier would match in a stale
  namespace. A tvdb job is never projected through a TMDB episode group
  (`_ordering_for_title` returns "tvdb"). Chokepoints: `corpus_dir_name` (`@tvdb` suffix), `load_precomputed_manifest`
  and `EpisodeMatcher._load_precomputed_manifest` (hidden under tvdb); the matcher's
  reference-file cache is keyed by the resolved reference dir; the chromaprint prepass is
  skipped. Under tvdb `season_episodes` never falls back to TMDB (returns `[]`, so an outage
  fails visibly). TMDB-keyed boundaries translate through the job's persisted 1:1 crosswalk
  or omit: disc contribution, per-track fingerprint contribution, corrected re-contribution,
  TheDiscDB export, inbound DiscDB/network hints. `POST /api/jobs/{id}/episode-namespace`
  is allowed only in REVIEW_NEEDED. Cache scripts skip `*@tvdb` dirs so they are never
  published. `tests/unit/test_matched_episode_consumers.py` fails until a new
  `matched_episode` parser is classified. TheTVDB's free tier requires the in-app attribution
  link (`TvdbAttribution.tsx`); the key ships via the `TVDB_API_KEY` secret. Spec:
  `docs/superpowers/specs/2026-10-08-thetvdb-episode-namespace-design.md`.
- **The ripped file's audio decides ASR, not the disc scan (#241).** `app/matcher/audio_streams.py`
  probes a file once (ffprobe, memoized) and `EpisodeMatcher.audio_plan` picks the stream:
  `match` / `untagged` / `unprobed` transcribe (with `-map 0:a:<n>`; the stream ffmpeg would
  pick by itself keeps the legacy cache keys, any other adds `#a<n>`), `foreign` / `no_audio`
  make the curator refuse with `audio_language_unsupported` after the chromaprint prepass. The
  prewarm reads the same plan. fpcalc fingerprints the whole file (its own stream pick), so
  chromaprint extraction/contribution is skipped when that pick differs from the planned stream.
  MakeMKV's language settings can drop disc tracks from the rip, so `DiscTitle.audio_languages`
  (SINFO attr 3 at scan time) is evidence for the review message only. TINFO attr 28 is
  MakeMKV's *metadata* language, not the audio language. Codes go through
  `app/core/languages.py` (`fre`/`fra`, `ger`/`deu` both occur). Spec:
  `docs/superpowers/specs/2026-10-20-non-english-content-design.md`.
- **A show can be matched in its own language (#241, phase 2).** `DiscJob.match_language` is
  decided once per subtitle download (`decide_job_match_language`, right after
  `decide_job_namespace`): the show's TMDB `original_language` (stored as `content_language`)
  when that language's references cover at least 80% of the season's episodes in the job's
  namespace (`SWITCH_MIN_SEASON_COVERAGE`, and never below `MIN_USABLE_REFERENCES`), else
  English; `match_language_note` records both counts. Like the namespace it rides in a ContextVar (`app/core/match_language.py`), bound
  beside `namespace_context` wherever references are read: `_run_match_single_file` after the
  subtitle wait, the prewarm, and the coverage, manual-subtitle and LLM routes. The subtitle
  download binds the show's language only around its own fetch
  (`_download_in_show_language`, before the decision, which counts what landed) and fetches
  English unbound afterwards, for tracks with only English audio; the status (and the gate on
  matching) comes from the job's match language. Providers read the bound language
  (OpenSubtitles `languages=`, Addic7ed by name, tvsubtitles only for the few it lists).
  `corpus_dir_suffix()` composes it after the namespace (`<id>@tvdb@de`), so
  references move to the language's own folder and the English precomputed pack is hidden with
  no parameter threaded through the matcher; `is_local_only_corpus_dir` (`"@" in name`) keeps
  every such folder out of the cache scripts. `audio_plan` defaults to the bound language, and
  `plan_title_audio` is the one per-title ladder the curator and the prewarm share: **English
  first** (an English stream wins, so a dubbed disc keeps today's path), else the show's language
  (`match` / `untagged` / `unprobed`), else the refusal naming both languages. Only a language in
  `ORIGINAL_FIRST_LANGUAGES` (one with a measured vote margin; empty until one is measured) tries
  its own stream before English. The chunk-vote margin is per language too: `identify_episode`
  reads `MATCH_LANGUAGE_VOTE_MARGIN_RATIOS` for the bound language (German 1.3, measured on one
  disc, #846; every other language, English included, keeps `CHUNK_VOTE_MARGIN_RATIO` 1.8), so
  an English-audio track in a German job, rebound to English by the curator, keeps 1.8.
  Whisper transcribes in the bound language (`language=` only
  off English, so English keeps `transcribe(audio_path)` and every cache key), and TF-IDF fits
  word n-grams except for `UNSPACED_LANGUAGES` (ja/zh/th): character n-grams (`char_wb`, 2 to 4)
  on a cosine scale no real disc has calibrated, so a confident match there is still held for
  review (`uncalibrated_language` in `match_details`, exempt from re-matching) and skips the LLM
  fallback when the hold is its only reason. English jobs are byte-identical: no suffix, key or extra probe. Plan:
  `docs/superpowers/plans/2026-10-25-match-in-show-language.md`.
- **Job visibility invariant**: every job must be reachable from at least one view. `GET /api/jobs` (dashboard) caps *terminal* jobs at `RECENT_TERMINAL_JOB_LIMIT` (10) but exempts non-terminal ones, because `GET /api/jobs/history` defaults to COMPLETED/FAILED only. Without the exemption a `REVIEW_NEEDED` job aged out of the dashboard and appeared nowhere (the row was never deleted; nothing hard-deletes `DiscJob`). History honours an explicit `state` for any state plus `include_all_states=true` as the backstop. Guarded by `TestJobVisibilityInvariant` in `tests/unit/test_api_routes.py`, so re-narrowing either query fails a test.
- **A job's MakeMKV source is a value, not a drive.** `DiscSource`
  (`app/core/disc_source.py`) answers "is this a physical drive?" once, for eject, sentinel
  re-arm, disc-hash, and the MakeMKV serialization lock. `DiscJob.source_spec` is the stored
  form (`dev:E:` / `disc:N` / `file:<backup>` / `iso:<file>`); `None` means "legacy, derive
  from `drive_id`", which `DiscSource.from_job` implements. Two traps: a `file:` source must
  NOT share the physical drive's `lock_key`, or extracting a backup blocks the next disc
  from being scanned; and a drive resolved to `disc:N` for `makemkvcon backup` keeps its
  originating letter for locking (`DiscSource.for_drive_index`), or a backup and a scan of
  the same drive would run two makemkvcon processes at once. Every scan/rip call site reads
  the source, not `drive_id` (they did not, and the backup was silently ripping from the
  ejected drive).
- **Import containers live in one place**: `app/core/media_formats.py` (`IMPORTABLE_VIDEO_EXTENSIONS`
  = mkv/mp4/m4v/ts/m2ts) gates the import scanner and browse, names organized files
  (`library_suffix`: the source's extension, never a forced `.mkv`), and picks the review media
  Content-Type. Rips and staging stay `*.mkv` globs because MakeMKV only writes MKV. Conflicts are
  per *slot*, not per name: `organizer._existing_media` treats `S01E01.mkv` and `S01E01.mp4` as
  one episode. A pick inside `BDMV`/`VIDEO_TS` (e.g. a `STREAM/*.m2ts` clip) is redirected to the
  enclosing backup by `import_scanner.enclosing_disc_backup`. `.vob` is deliberately unsupported.
- **Import path ownership**: a staging path is owned by an *in-flight* job (hard block, not overridable) and merely recorded by a *completed* one (soft block, overridable via `force_keys`). `FAILED` never blocks. Rules live in `app/services/import_guard.py`; `POST /api/import/start` returns `{job_ids, blocked[]}` and never 409s.
- **ASR GPU runtime**: faster-whisper→CTranslate2 supports **NVIDIA CUDA only** (no Metal/ROCm), needing cuDNN 9 + cuBLAS (~1.2 GB). Those libs are NOT bundled — `app/matcher/cuda_runtime.py` downloads them on demand (opt-in) into `~/.engram/cuda/` and registers them (Windows `add_dll_directory`; Linux ordered `ctypes.CDLL` preload) before the first model load. The **effective** device is resolved ONCE at `job_manager.start()` via `set_asr_device()`; every call site reads it through `detect_asr_device()`, so the `/api/asr-status` badge, the match semaphore, and the model loader can't disagree. `gpu_detected()` is the raw hardware probe; `cuda_compute_type()` picks float16/int8_float16/float32 per `get_supported_compute_types` so Pascal GPUs don't fail. Endpoints: `POST /api/asr/gpu/enable|disable`. Dev: `uv sync -E gpu` installs the pip `nvidia.*` packages, which `register_cuda_runtime()` falls back to.
- **Review playback is a handoff, never a transcode.** The media endpoint serves
  the raw MKV untouched and the `.m3u` hands it to a native player. **Do not
  "fix" this by adding ffmpeg.** MakeMKV remuxes losslessly, so a rip holds
  disc-native codecs (MKV container, MPEG-2/HEVC video, DTS/TrueHD/AC3 audio)
  that no browser decodes, and the VLC browser plugin died with NPAPI, so
  in-browser playback would require transcoding. ffmpeg is auto-detected
  but **not bundled** (`engram.spec` ships only `fpcalc`), so it cannot be
  depended on. Path resolution is `output_filename` then `organized_to`, always
  from the DB and never from the client, constrained by
  `is_within_configured_roots` to staging + both library roots +
  `import_watch_path` + the job's own `staging_path` (manual imports live
  wherever the user picked, so omitting the last two 403s every import).
  Disc-derived label text goes through `sanitize_playlist_field` because `.m3u`
  is line-oriented and a crafted volume label can otherwise forge a second
  entry. The playlist URL comes from the request `Host`, never `settings.host`.
  Rationale: `docs/superpowers/specs/2026-08-22-review-external-player-design.md`.
- **Notification events**: `EVENTS` in `app/core/discord_notifier.py` maps `JobState` to
  presentation. Terminal events arrive via `on_terminal_state`; `REVIEW_NEEDED` arrives via
  `on_transition`, which receives `(job_id, to_state, from_state)` so a same-state
  re-broadcast does not re-notify. `RIPPED_EVENT` sits deliberately OUTSIDE `EVENTS`: "the
  disc is copied and out of the drive" is a hardware milestone, not a `JobState`, and it must
  fire for a disc that then parks in review. It is delivered from `JobManager._release_drive`,
  the single chokepoint for the three places that finish with the drive (end of rip, mid-rip
  eject, end of re-rip), and carries a `rip_outcome` of Complete / Stopped early / Re-rip.
  Unlike the other three toggles it defaults OFF with `server_default 0`, because an opt-in
  event must read a NULL as disabled rather than enabled.

## TMDB Configuration

The TMDB setting (`tmdb_api_key` in config) accepts a **TMDB Read Access Token** (v4 auth), not the shorter "API Key" (v3 auth). The Read Access Token is a long JWT string starting with `eyJ...`. The env variable name stays `TMDB_API_KEY` for backwards compatibility.

## Error Handling Patterns

### Backend Error Handling

- **Principle**: Use specific exception types from `app/core/errors.py`, never bare `except` clauses
- **Logging**: Always log exceptions with `exc_info=True` for full stack traces
- **Recovery**: Distinguish between recoverable errors (log warning, continue) and fatal errors (log error, raise)
- **State consistency**: Failed operations should leave jobs in a valid state: move the job to `FAILED` through `JobStateMachine.transition` (which fires terminal callbacks such as Discord notifications), not by assigning `job.state`, and record the message in its `error` field
- **Decorator**: `@handle_errors` (`app/core/errors.py`) is available; services currently handle errors inline

### Frontend Error Handling

- **API calls**: Use try-catch with user-friendly error alerts
- **WebSocket**: Auto-reconnect on disconnect with exponential backoff
- **State recovery**: Reload job list on reconnect to sync state

## WebSocket Message Types

Messages are flat JSON objects: `type` plus the fields below at the top level. `gpu_status` is the
one exception (its payload sits under `data`). Optional fields are omitted when unset, so the
frontend merges updates (`{...job, ...message}`) without blanking existing values.

### Server → Client Messages

| Type | Fields | Description |
|------|--------|-------------|
| `job_update` | `job_id`, plus any of `state`, `progress`, `speed`, `eta`, `current_title`, `total_titles`, `error`, `content_type`, `detected_title`, `detected_season`, `review_reason`, ... | Job change; `state` omitted means unchanged (progress-only update) |
| `title_update` | `job_id`, `title_id`, `state`, plus any of `matched_episode`, `match_confidence`, `match_stage`, `match_progress`, size fields, `match_details`, `organized_to`, `is_extra`, ... | Any per-track change (rip, match, organize, failure) |
| `titles_discovered` | `job_id`, `titles`, `content_type`, `detected_title`, `detected_season` | Scan results |
| `subtitle_event` | `job_id`, `status`, `downloaded`, `total`, `failed_count` | Subtitle download progress |
| `backup_progress` | `job_id`, `current_bytes`, `total_bytes`, `speed`, `eta` | Full-disc backup copy progress |
| `move_progress` | `job_id`, `title_index`, `source_name`, `current_bytes`, `total_bytes`, `speed`, `eta`, `done` (flat, every key always present) | Cross-device organize copy progress; `done: true` once per title after the destination's size was verified against the source's (`MoveProgressReporter`, `app/services/move_progress.py`) |
| `operation_progress` | `job_id`, `operation_id`, `status`, `stage`, `message`, `error` (flat, every key always present) | Stage transition of a non-blocking review Process (`POST /api/jobs/{id}/process` answers 202; `GET /api/jobs/{id}/operation` is the poll backstop; registry `app/services/review_operation.py`, SPEC-052) |
| `drive_event` | `drive_id`, `event` (`"inserted"`\|`"removed"`), `volume_label` | Physical disc inserted/removed |
| `drive_armed` | `drive_id`, `identity` (`null` = disarmed) | Manual identity armed on a drive |
| `parked_discs` | `discs` | Discs parked awaiting action |
| `fingerprint_disclosure_required` | `pending_count`, `pseudonym`, `server_url` | Fingerprint-contribution disclosure prompt |
| `update_status` | `state`, `current_version`, `is_frozen`, ... | App self-update status |
| `gpu_status` | `data`: `{"state": "idle"\|"downloading"\|"installing"\|"error", "downloaded", "total", "error"}` | CUDA-runtime download progress (`broadcast_gpu_status`) |
| `ping` | none | Heartbeat |

### Client → Server Messages

No client messages currently supported (WebSocket is server-push only).

### WebSocket Contract Validation

**CRITICAL**: Parameter names must match exactly between layers:
- `EventBroadcaster` methods → `ConnectionManager` methods → WebSocket messages
- Example bug: Using `error_message=` when parameter is `error=` causes TypeError

**Validated contracts** (from integration tests):
- `broadcast_job_update(..., error=str)` — NOT `error_message`
- `broadcast_subtitle_event(job_id, status, downloaded, total, failed_count)` — NO `error_msg` parameter
- All state changes must use `JobState` or `TitleState` enum values

**Testing**: Integration tests validate WebSocket parameter contracts end-to-end

## Security Considerations

### API Endpoint Security

- **Sensitive data**: API keys (MakeMKV, TMDB) are **redacted** in `GET /api/config` responses (masked as `"***"`)
- **Configuration updates**: `PUT /api/config` accepts new values but never returns them in response
- **Debug endpoints**: Simulation endpoints (`/api/simulate/*`) only available when `DEBUG=true` (env var or `.env`)
- **Path traversal**: All file paths validated to prevent directory traversal attacks
- **CORS**: Defaults to `localhost:5173` / `127.0.0.1:5173` (Vite dev server); the `cors_origins` setting (comma-separated) replaces the default list

### Configuration Storage

- **Sensitive values**: MakeMKV keys, TMDB tokens stored in `backend/engram.db` (SQLite)
- **File permissions**: Database file should have restrictive permissions in production
- **Environment variables**: `.env` file (if used) should never be committed (included in `.gitignore`)

## Configuration Management

### Configuration Sources (Priority Order)

1. **Database** (`app_config` table) — Runtime configuration, editable via API
2. **Environment variables** (or optional `.env` file) — Server-level settings (DEBUG, HOST, PORT, DATABASE_URL, DB_ECHO). `DB_ECHO=true` enables verbose SQLAlchemy SQL tracing (default off; decoupled from DEBUG so the E2E backend can run with DEBUG=true without flooding logs)
3. **Defaults** — Hardcoded in `AppConfig` model

### Configuration Flow

```
User edits config in ConfigWizard
  ↓
PUT /api/config
  ↓
Update AppConfig in database
  ↓
JobManager reloads config on next operation
  ↓
Components use updated settings
```

### Key Configuration Fields

- **Paths**: `staging_path`, `library_movies_path`, `library_tv_path`, `makemkv_path`, `ffmpeg_path`
- **API Keys**: `makemkv_key`, `tmdb_api_key` (redacted in responses)
- **Matching**: `max_concurrent_matches` (default: 3), threshold constants in Analyst
- **Conflict resolution**: `conflict_resolution_default` ("skip" | "overwrite" | "ask")
- **Manual review**: `always_review` (bool, default false) — `check_job_completion` parks
  every disc in REVIEW_NEEDED instead of finalizing. Checked AFTER the escalation ladders
  (so the review opens with the matcher's best guess pre-filled) and gated on `has_matched`
  (a disc with nothing left to organize must not be parked, or the review page can't finish it).
  Movies never reach `check_job_completion`: their gate is `_hold_movie_for_always_review` in
  `JobManager._finalize_ripped_movie` (disc rips, post-rip identity answers and imports all end
  there), after feature resolution. It moves "keep"-policy extras to the held state (is_extra +
  REVIEW), because the review's Select deletes every other rip that is not held (#937).
- **Disc backup**: `backup_before_rip` (bool, default false, `server_default 0`) plus
  `backup_path`. When on, `IDENTIFYING` hands the disc to `BACKING_UP`, which copies it
  whole to `<backup_path>` and then extracts from the copy, so the drive is released at
  the end of the backup rather than at the end of the rip. **Every backup problem degrades
  to a direct rip** (recorded in `backup_status` / `backup_status_reason`): enabling the
  setting must never make a disc less likely to finish. The one exception is a backup whose
  re-scan cannot be reconciled onto the stored title indices, which parks in
  `REVIEW_NEEDED` because the disc has already been ejected. Engram never deletes a
  completed backup; a retried backup keeps at most one stale `.partial` (see
  `Extractor.backup_disc`). Routing lives in one place,
  `identification_coordinator.next_state_after_identify`, because five sites hand a disc
  onward and they must not drift.
- **Discord notifications**: `discord_template_completed` / `discord_template_failed` /
  `discord_template_review` (customizable embed description, chevron `{{var}}` mustache
  syntax, see `app/core/discord_notifier.py::ALLOWED_TEMPLATE_VARS`; empty string = built-in
  default). Per-event toggles `discord_notify_completed` / `_failed` / `_review`.
  `discord_mention_review` rides as message `content` (embeds do not resolve mentions).
  `dashboard_base_url` makes notifications link to `/history/{job_id}`; it is deliberately
  exempt from `is_safe_remote_url` because a LAN address is the expected value and the
  server never fetches it.

### Configuration Validation

Validation occurs in:
- **Pydantic models**: Type checking, required fields
- **API routes**: Path existence checks, MakeMKV license validation
- **Validation endpoints**: `POST /api/validate/makemkv`, `POST /api/validate/ffmpeg`, `GET /api/detect-tools`
- **JobManager**: Pre-flight checks before starting jobs

## Testing Guidelines

### Backend Testing

**Unit tests** (`tests/unit/`):
- Test individual modules in isolation (Analyst, Extractor, Curator, StateMachine, EventBroadcaster, ConfigService, TMDB, validation, etc.)
- Mock external dependencies (MakeMKV CLI, TMDB API, filesystem)
- Fast execution (< 1 second per test)

**Integration tests** (`tests/integration/`):
- Test complete workflows from disc insertion through completion
- Use simulation endpoints to avoid physical disc requirements
- Test real database operations with cleanup fixtures
- Validate WebSocket message broadcasting end-to-end
- Files: `test_workflow.py`, `test_simulation.py`, `test_websocket_e2e.py`, `test_error_recovery.py`, `test_movie_edition_workflow.py`, `test_subtitle_workflow.py`

**Pipeline tests** (`tests/pipeline/`):
- Snapshot-based pipeline tests for classification, organization, and flow scenarios
- Files: `test_classification.py`, `test_play_all_detection.py`, `test_generic_label_flow.py`, `test_concurrent_jobs.py`, `test_ambiguous_movie_flow.py`, `test_organization_paths.py`, `test_tv_episode_pipeline.py`

**Real data tests** (`tests/real_data/`):
- Tests requiring actual MKV files (auto-skipped if files don't exist)
- Files: `test_real_episode_matching.py`, `test_real_disc_classification.py`, `test_snapshot_capture.py`

**Setup pattern**:
```python
@pytest.fixture
async def client():
    """AsyncClient with ASGITransport for FastAPI testing."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac

@pytest.fixture(autouse=True)
async def setup_db():
    """Clean database between tests."""
    await init_db()
    async with async_session() as session:
        await session.execute(text("DELETE FROM disc_titles"))
        await session.execute(text("DELETE FROM disc_jobs"))
        await session.commit()
```

**Key patterns**:
- Use real `async_session` from app (not mocked)
- Clean data between tests with autouse fixture
- Use simulation endpoints (`POST /api/simulate/insert-disc`)
- Poll job state with asyncio.sleep() for async workflows
- Accept simulation auto-start behavior in test expectations

**Running tests**:
```bash
cd backend
uv run pytest                    # All tests
uv run pytest tests/unit/        # Unit tests only
uv run pytest tests/pipeline/    # Pipeline tests only
uv run pytest -k test_name       # Specific test
uv run pytest --cov=app          # With coverage
```

### Frontend Testing

**Unit tests**: Vitest + React Testing Library, colocated as `*.test.ts(x)` beside the component; run with `npm run test:unit`.

**E2E tests** (`frontend/e2e/`):
- Full UI workflow testing using Playwright
- Requires backend running with `DEBUG=true`
- Uses simulation endpoints to fake disc insertion/ripping
- Tests user interactions (clicking, form submission, WebSocket updates)

**Running E2E tests**:
```bash
cd frontend
npm run test:e2e           # Headless mode
npm run test:e2e:ui        # Interactive mode with browser UI
```

### Manual Testing with Simulation

For development without physical discs:

1. Start backend with `DEBUG=true` (set env var or add to `.env`)
2. Use simulation endpoints to trigger workflows:
   ```bash
   # Insert TV disc
   curl -X POST localhost:8000/api/simulate/insert-disc \
     -H "Content-Type: application/json" \
     -d '{"volume_label":"SHOW_S1D1","content_type":"tv","simulate_ripping":true}'

   # Advance job through states
   curl -X POST localhost:8000/api/simulate/advance-job/1
   ```
3. Observe UI updates in real-time via WebSocket

## External Dependencies

- **MakeMKV** (`makemkvcon64.exe`) must be installed with a valid license key
- **uv** for Python dependency management (not pip)
- **Playwright** for E2E tests (`npx playwright install` to set up browsers)
- SQLite database stored at `backend/engram.db`
- Subtitle cache stored at `~/.engram/cache/`
- Logs written to `~/.engram/engram.log`

## Release and Changelog

**The GitHub release page is generated from `CHANGELOG.md`, not from GitHub's auto-generated PR list.** At release time, `release.yml` runs `backend/scripts/extract_changelog.py` to pull the section for the version being tagged and uses it as the release body, then appends a `**Full Changelog**` compare link. So the curated changelog *is* the release notes — keep it good.

- **Before cutting a release, `CHANGELOG.md` MUST contain a curated `## [X.Y.Z] - YYYY-MM-DD` section whose version matches `backend/pyproject.toml`.** CI enforces this: the `changelog-version-check` job (`ci.yml`) runs the extractor in `--check` mode against the pyproject version and fails the PR if the section is missing — so a release PR can't merge without its changelog entry.
- **Section format** (Keep a Changelog): open with a one-line italic `_Highlights: …_` summary (this leads the release notes), then `### Added` / `### Changed` / `### Fixed` / `### Removed` as needed. Reference PRs as `(#NNN)`. Write user-facing prose, not commit subjects.
- **`[Unreleased]`** holds entries accumulated between releases; move its content into the new `## [X.Y.Z]` section as part of the release PR. Extraction targets a concrete version and never returns `[Unreleased]`.
- **Parallel-PR conflicts auto-resolve.** `CHANGELOG.md merge=union` in `.gitattributes` (git's built-in union driver, no per-clone config) combines concurrent `[Unreleased]` entries automatically on `git rebase`. Cosmetic caveats (bullet order, rare duplicate subsection headers) are absorbed by the release-PR curation pass; release extraction is unaffected. Full assessment: `docs/superpowers/reviews/2026-06-02-changelog-conflict-friction.md`.
- **Release flow**: a `chore: release vX.Y.Z` PR (bump the version files + write the CHANGELOG section) → squash-merge → `tag-release.yml` tags from `main` → `release.yml` builds binaries and publishes the release with the extracted notes.
- **The release PR also re-reads the README fork section.** Walk the fork's commits since the previous `v*-fork.N` tag and confirm each user-visible one has its bullet under `### Fork-only features` (delete bullets upstream has since adopted). This is the last cheap moment to catch drift: after the tag, the omission is live in the published image's documentation. Say in the PR body that the section was checked, or list what you added.
- **`main` is protected by a repository ruleset (2026-12-11): pull requests only.** The ruleset `main: pull request + CI Gate` requires a PR and two green checks — `CI Gate` and `Fork README Check` — forbids deletion and non-fast-forward pushes, and has **no bypass actors**, so a direct `git push origin main` is rejected with *"push declined due to repository rule violations"*. Land work with a branch + PR (`gh pr merge --squash`), never a direct push.
- **No merge queue; `main` does not require up-to-date branches.** GitHub rejects the `merge_queue` ruleset rule on this user-owned repo (422, 2026-10-21), so `strict_required_status_checks_policy` stays `false`: a green PR that is BEHIND can merge without an update-branch + 20 min CI re-run. The cost is that two PRs green on their own can break `main` together; CI on `main` catches it. There is no `--admin` escape now — the ruleset has no bypass, so recovering from a broken workflow means editing the ruleset, not forcing a push. The `merge_group` triggers in `ci.yml` stay, so a queue works as-is if the repo moves to an organization.
- **Preview locally**: `python3 backend/scripts/extract_changelog.py --version X.Y.Z` (or `uv run python …` on Windows) prints exactly what the release body will contain.
- **Contributor credit is automated.** External contributors are listed in each release body via `backend/scripts/contributors.py --release-section` (wired into `release.yml`, appended between the changelog body and the Full Changelog footer) and thanked on PR merge by `contributor-welcome.yml`. Convention: changelog entries for external contributions append `(#NNN, thanks @user!)`. As part of the `chore: release` PR, regenerate `CONTRIBUTORS.md` with `python backend/scripts/contributors.py --roster --repo Jsakkos/engram > CONTRIBUTORS.md` (a human commit — protected `main` rejects bot pushes, GH006). "Who counts as external" (owner + bots excluded) lives once in `contributors.py`.
