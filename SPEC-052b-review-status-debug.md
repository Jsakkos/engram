# SPEC-052b — Non-blocking Process, status bar and review Debug view

**You are implementing this spec. Read it fully, do the work in this repository, run the gates, and commit. Do not push, tag, deploy or open a PR.**

## The problem (measured on the deployed fork)

1. `POST /api/jobs/{id}/review/batch` and `POST /api/jobs/{id}/process-matched` block for the whole
   organize. A 39.5 GB title crossing `/staging` → CIFS takes ~25 minutes; openresty answers
   `504 Gateway Time-out` while the backend copy is still running and will succeed.
2. The review page's Process button only changes its label to `Processing…`. There is no status
   bar before the first `move_progress` byte sample, and no indication of which stage Engram is in
   (submitting selections, processing titles, moving bytes, verifying) — the principal cannot tell
   whether anything started.
3. There is no way to see what is happening under the hood from the review screen.

The principal approved: a status/loading bar on Process, a Debug toggle in the review header with
an inline panel under the progress bar, and a real fix for the 504 — not just a longer proxy timeout.

## Deliverables

### D1 — Additive non-blocking process API (backend)

Suggested files: `backend/app/api/routes.py` (models near `ReviewBatchRequest`), a new service such
as `backend/app/services/review_operation.py`, `backend/app/services/event_broadcaster.py`,
`backend/app/api/websocket.py`.

- Add `POST /api/jobs/{job_id}/process` with body `{ decisions: [...] }` (reuse `ReviewDecision` /
  `ReviewBatchRequest` shapes). It must return **202 immediately**, before any decision is applied
  and before any file I/O, with `{ job_id, operation_id, status: "running" }`. Run the work in an
  `asyncio.create_task` and keep a strong reference so it is not garbage-collected.
- Inside the task: re-fetch the job in a fresh session (never use a request-scoped session after the
  response), then (1) apply the decisions through the existing proven paths, (2) call
  `process_matched_titles`, (3) update operation state at each stage. For movies, honour the
  SPEC-050 single-title rule: `apply_review_batch` refuses multi-decision movie batches, so apply
  decisions one at a time through `apply_review` / the file-as-extras flow as the existing code
  does. **Read the actual code and follow it; do not assume the call shape.**
- One active operation per job: a duplicate POST while one is running returns `409` carrying the
  existing `operation_id`, never a second organize. If the job is already `COMPLETED`/`ORGANIZING`,
  return 202 with a terminal snapshot rather than a 400.
- Operation record fields: `operation_id`, `job_id`, `status` (`running|succeeded|failed`),
  `stage` (`queued|submitting|processing|organizing|finalizing|done`), `message`, `decision_count`,
  `started_at`, `updated_at`, `finished_at`, `error`. Bounded in-memory registry (last ~20) — no DB
  migration. `GET /api/jobs/{job_id}/operation` returns the latest record (`?operation_id=` optional);
  after a process restart return `200 {status:"unknown", stage:"unknown"}` so the client can fall
  back rather than crash.
- Broadcast a flat `operation_progress` WS message on each stage transition, with every key always
  present: `type`, `job_id`, `operation_id`, `status`, `stage`, `message`, `error`. Mirror the
  `move_progress` implementation style (ConnectionManager + EventBroadcaster + flat payload).
- Existing `/review`, `/review/batch` and `/process-matched` endpoints keep their current behaviour
  and tests. This endpoint is additive; legacy clients still work.

### D2 — Process status/loading bar (frontend)

Suggested files: `frontend/src/components/ReviewQueue.tsx`, new
`frontend/src/components/ReviewQueue/OperationStatusPanel.tsx`, `frontend/src/api/client.ts`,
`frontend/src/types/index.ts`, `frontend/src/hooks/useWebSocket.ts`.

- The Process button calls the new endpoint with the current decisions and **immediately** shows a
  visible status panel: stage label, elapsed seconds, and a bar. Use `SvProgressBar`; render an
  indeterminate animation while no byte total is known, and switch to the real percent from
  `move_progress` when bytes arrive. Keep `MoveProgressPanel` for the GB/speed/ETA detail.
- Keep the panel visible while work runs; do not navigate home until the operation reaches a
  terminal state. On `succeeded`, navigate home (or refresh the job); on `failed`, show the error and
  stay. Preserve existing busy gating, conflict checks and keyboard shortcuts.
- Subscribe to `operation_progress` for instant updates and poll the operation GET about once a
  second as a backstop; stop polling on a terminal state. Reconnect/reload must not leave a stuck
  bar: an `unknown` record falls back to the job state.
- Backward compatibility: if the endpoint is absent (404/405) or the request dies in transport or
  with 502/503/504, fall back to the current `submitPendingSelections()` + `/process-matched`
  sequence and keep the existing `moveGrace` "Still working — check the progress bar" notice. Never
  render the raw 504 HTML body as an error.

### D3 — Debug view in the review header

- Add a `Debug` header button (`aria-label`, `data-testid="review-debug-toggle"`) beside the existing
  header actions in both TV and movie review layouts. It toggles an inline panel placed directly
  under the progress bar, off by default, state local to the component.
- Panel contents, all from data the review page already sees:
  - operation id/status/stage, elapsed, last-update time, error string;
  - REST log — last 20 review-page calls (method, path, status, duration ms), instrumented locally;
  - WS log — last 30 events with type/time and a compact summary (move bytes, job state,
    operation stage);
  - move details — source name, bytes/total, percent, speed, ETA, title index, done;
  - current job state, decision count and a Copy-JSON button.
- Cap both logs, render as plain text, and never include API keys/tokens or raw secret config. Use
  the existing dark Synapse `sv` tokens and the component's existing styling conventions.

### D4 — Tests and gates

- Backend unit tests must prove: 202 is returned **before** the job manager is awaited (a blocked
  mock that would hang the request if awaited), 409 on a concurrent duplicate, GET reflects stage
  transitions and a failure's error, the WS event is emitted, and the movie single-title rule holds.
- Frontend vitest tests: the status bar appears immediately after the click with a stage label; it
  stays visible on a 504; the Debug toggle opens/closes and renders captured REST/WS entries; a
  seeded secret string is never rendered. Keep existing `ReviewQueue` tests green.
- Gates (quote real summary lines):
  ```
  cd backend && uv sync --frozen && uv run pytest tests/unit/ -q
  cd frontend && npm run test:unit
  cd frontend && npm run build
  ```
  Re-derive the baseline rather than trusting a number from this spec; do not pad counts and do not
  "fix" unrelated pre-existing failures. Fix only regressions your change introduces, then re-run.
- Commit as `feat(review): non-blocking Process with status bar and debug view (SPEC-052)`.
  **Do not push, tag, deploy or open a PR** — the orchestrator handles those steps.

### D5 — Docs

Update `docs/troubleshooting.md` section "Saving a review shows 504 Gateway Time-out" to lead with
the new non-blocking Process path while keeping the existing guidance for legacy clients and the
proxy-timeout advice. Add `operation_progress` to `docs/architecture/websocket.md`.

## Do not touch

- Untracked files `SPEC-ENC-01.md` and `frontend/shot_deployed.cjs` are prior work — leave them
  byte-identical and untracked.
- No `git reset --hard`, no force-push, no history rewrite, no new dependencies unless essential.

## Report back

Report the commit SHA, files changed, the three gate summary lines, and anything in this spec you
found to be **wrong about the code** — especially the assumed call shapes of `apply_review_batch` /
`process_matched_titles`, the request-session lifetime, the WS broadcast pattern, or the baseline
test count. Treat a substantive correction as a finding to verify and record, not as noise. Also
state any gap you deliberately did not implement and why.
