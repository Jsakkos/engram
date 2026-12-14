# SPEC: every successfully organized movie video enters the encode hook

Derived from the **working tree** at `HEAD 01e305a9` (`~/.hermes/engram-enc/src`), not from
the deployed image. The spec was committed at `5a02afa5`; that commit changes only this
document, so the code tree is still `b7839b98…`. Line numbers below are working-tree
coordinates at that commit and are **approximate**: function/branch names are authoritative. The implementer must open the files
and re-derive every anchor before editing, and must report any claim in this spec that the
code refutes.

## Goal

Engram currently calls `encode_hook.after_organize` only on TV organization:
`finalization_coordinator.py:2437` (`_finalize_tv_if_resolved`) and `:2701`
(`process_matched_titles`). Every movie organize path files untouched MakeMKV masters with
no `<src>.engram-av1.json` marker, including discs that reach staging through
`always_review`. Add the same post-organize hook call to **every movie path that
successfully files a video into Engram's staging root**, following the TV ordering exactly:
persist title/job state first, then `await asyncio.to_thread(encode_hook.after_organize,
path, context=..., loop=...)` with the running loop captured in async context; fail-open;
never let the hook delay or fail the organize commit.

### Non-goals (do not do these)

- No write to `/media/tv`, `/media/movies`, `Videos/`, `Movies/`, or any library path. The
  organizer already owns filing; this change only queues the encode of files it filed.
- No change to domain gates (`encode_hook.in_domain`, `_DOMAIN_ROOTS`, retry roots), to the
  classifier, to `ENGRAM_ENCODE_*` config defaults, or to the `always_review` gate.
- No hook call on `skipped`, `FILE_EXISTS`, failed branches, missing-source branches, or
  on a job that only changed state without moving a file.
- No scheduled, watcher, classifier-only, or retry-endpoint trigger; no change to
  `encode_hook.py` itself.
- No reorganization of TV paths; they already have the call sites and stay as they are.
- Do not add a hook call inside `apply_review_batch`: the movie batch delegates to
  `apply_review`, so a new call there would double-queue. Cover the batch path with a test.
- Do not hook `job_manager.amend_title_assignment`: that re-files an already-organized TV
  title and is not a fresh video entering staging.

## Files that may change

1. `backend/app/services/job_manager.py`
2. `backend/app/services/finalization_coordinator.py`
3. `backend/tests/unit/` — add a new focused test module and/or extend existing movie tests.

Anything else needs a spec amendment first. Do not edit `encode_hook.py`, `organizer.py`,
config files, compose files, or the database.

## Why these files — measured call-graph evidence

- `job_manager.py:4336` `_finalize_ripped_movie` is the shared rip tail. It is handed to
  `IdentificationCoordinator` as a `finalize_movie=` callback at `:343` (registration, not
  a call) and is directly called at `:1268` (`_resume_movie_post_rip`) and `:4271` (rip
  end); `identify_from_staging` lives in `identification_coordinator.py:1268` and reaches
  it through the callback. It calls
  `movie_organizer.organize` (`:4439`) or `organize_movie` (`:4452`); its success branch is
  `:4512`, title commit `:4546`, `transition_to_completed` `:4548`. It has **zero** encode
  references. `job_manager.py` has **zero** `after_organize` references.
- `finalization_coordinator.py:1779` `apply_review` — movie single-select review path:
  `organize_movie` at `:1947` / `movie_organizer.organize` at `:1964`; success branch
  `:1993`, transition `:2028`, no encode call in that branch.
- `finalization_coordinator.py:2083` `_file_movie_as_extras_locked` (reached from
  `file_movie_as_extras` `:2062`): `organizer.organize_movie_extras` at `:2118`, title update
  loop `:2132`, transition `:2163`, no encode call.
- `finalization_coordinator.py:2492` `apply_review_batch` movie branch delegates to
  `apply_review` at `:2553` (TV branch delegates to `_finalize_tv_if_resolved`, already
  hooked).
- Existing TV pattern to copy verbatim in shape: `_finalize_tv_if_resolved`
  (`finalization_coordinator.py:2406` sets `_encode_pending` on success, `:2430` commits,
  `:2433-2442` captures `asyncio.get_running_loop()` and awaits
  `asyncio.to_thread(encode_hook.after_organize, path, context=_encode_context(job,
  disc_title), loop=loop)`); `process_matched_titles` (`:2670`, `:2694`, `:2697-2706`).
  `_encode_context` is defined at `finalization_coordinator.py:41`; it never raises and
  builds a classifier hint from job + title fields.

## Interface contract

- `encode_hook.after_organize(final_path, *, context=None, loop=None, forced_class=None)`
  (`encode_hook.py:1676`) returns `None`, is fail-open (`is_enabled()`, file/suffix/domain
  checks, idempotency marker), and may be called with the *final staged path* only.
- Reuse the existing `_encode_context(job, title)` helper; import it into `job_manager.py`
  through the existing `from app.services.finalization_coordinator import (...)` block.
  Import the `encode_hook` module in both files (`from app.services import encode_hook`);
  no circular import: `encode_hook` does not import either service.
- In each success branch, build a de-duplicated list of `(final_path, title)` pairs for
  **every** file the organizer reported as filed:
  - rip tail: each title's newly assigned `t.organized_to` (feature from
    `organize_result["main_file"]`, extras from `extras_mapping`); skip falsy paths;
  - review single-select: `org_result["main_file"]` plus every truthy
    `org_result["extras_mapping"]` destination (the kept-extras loop assigns these);
  - file-as-extras: every truthy destination in `result["moved"]`.
  Use the corresponding `DiscTitle` as context where one exists; for an organizer-reported
  extra with no matching title row, use the feature title's context with `is_extra=True`.
  De-duplicate by path so one file is queued once.
- Ordering in **all three** success branches: set title state and `organized_to`, then an
  explicit `await session.commit()` (the rip tail already has one at `:4546`; add one in the
  two coordinator branches, which currently commit only inside `transition_to_completed`),
  **then** the awaited hook loop, **then** `transition_to_completed` / final log. This
  mirrors the TV pattern; a long encode must not hold the organize session open or leave
  state uncommitted. `JobStateMachine.transition()` itself commits at
  `job_state_machine.py:166` and fires terminal callbacks, so the state is durable twice.
- Keep `loop = asyncio.get_running_loop()` inside the async function immediately before each
  `asyncio.to_thread` call; the worker thread has no loop. Follow the TV call shape
  (positional path, keyword `context=` and `loop=`).
- Do not wrap the hook in `try/except` that changes job state: `after_organize` is
  fail-open by contract. Do not await it in a background task that outlives the request;
  keep the same awaited inline shape as TV.

## Correctness traps

- `skipped` / `FILE_EXISTS` / failed movie branches return different result shapes
  (`main_file` may be `None`). Never feed them to the hook; a `None` path is not a filed file.
- `job_manager._finalize_ripped_movie` reuses `ripped_titles` after
  `_resolve_multi_title_movie` may have deselected entries; do not assume index 0 is the
  feature. The hook uses assigned `organized_to`, not a guessed title.
- `apply_review` deletes unselected rips before organizing. Only call the hook for the
  organizer's *reported* destinations, never for `output_filename` values of deleted files.
- `movie_organizer.organize` and `organize_movie` expose filed extras through
  `extras_mapping`; `_file_movie_as_extras_locked` uses `moved`. Reading only `main_file`
  leaves extras unencoded — the same half-fix the skill warns about.
- SQLAlchemy sessions in this repo use `expire_on_commit=False` (`app/database.py:74`), so
  contexts technically remain readable after commit; building them inside the open session
  is still the safe, TV-shaped pattern. Capture them in async context before crossing into
  the worker thread.
- A movie batch must not gain a second hook call; its decisions call `apply_review`.
- `ENGRAM_ENCODE_HOOK` may be off in a test environment; the call still must be present and
  observable through a patched `encode_hook.after_organize`.

## Tests (hermetic, no real ffmpeg, no library writes)

Add/extend unit tests under `backend/tests/unit/`, using the existing fixtures
(`_unit_session_factory`, `ws_manager` no-op patches, `FinalizationCoordinator`,
`JobStateMachine`, Mock organizer returns). Patch
`app.services.finalization_coordinator.encode_hook.after_organize` (the module object is
shared with `job_manager` after import) with a synchronous `Mock` and assert paths,
context and ordering.

1. Rip tail success: `_finalize_ripped_movie` calls the hook once for `main_file` and once
   for each filed extra. Assert the commit happened before the hook (e.g. assert title rows
   are COMPLETED with `organized_to` when the mock is invoked, via a side effect that reads
   the DB).
2. Rip tail `skipped`, `FILE_EXISTS` and `success=False`: zero hook calls.
3. Movie `apply_review` success (both `organize_movie` and folder-scan branches where
   practical): hook receives the feature path and extras destinations with `is_extra=True`
   in context; state is committed when the hook runs.
4. Movie `apply_review` skip and FILE_EXISTS: zero hook calls.
5. `file_movie_as_extras` success: hook called once per destination in `moved`; failed
   result: zero calls.
6. `apply_review_batch` movie path: the single accepted decision reaches the hook exactly
   once for the feature (delegation proof).
7. A hook that raises (patched `side_effect=RuntimeError`) does **not** fail the organize:
   job reaches COMPLETED and the error is swallowed/logged — confirms fail-open at the call
   site even if the real hook's own contract is fail-open. Note: if the chosen implementation
   relies solely on `after_organize`'s internal fail-open, pin that instead by calling the
   real function with `ENGRAM_ENCODE_HOOK=0`; do not add a local `try/except` just to pass
   this test.

Do not delete or rewrite existing movie tests. Run the focused movie suite yourself:
`cd backend && uv run pytest tests/unit/test_movie_bonus_disc.py
tests/unit/test_movie_review_conflict.py tests/unit/test_movie_import_organize.py
tests/unit/test_movie_extras_policy.py tests/unit/test_finalization_coordinator.py
tests/unit/test_job_manager.py <new test module> -q`. Baseline of the first four files at
this HEAD: `44 passed in 60.16s` (measured 2026-12-01). A full `tests/unit/` run takes about
6 minutes; the orchestrator will run that twice — do not spend your turn budget on it.

## Acceptance (orchestrator will run)

- `cd backend && uv sync --frozen && uv run pytest tests/unit/ -q`, twice, with both summary
  lines identical or any instability reported.
- `git grep -nE 'after_organize|encode_hook' backend/app/services/job_manager.py
  backend/app/services/finalization_coordinator.py` shows the two existing TV call sites
  plus the new movie call sites; name each movie path in the report.
- No commit by the agent is required; leave changes uncommitted in the working tree for
  orchestrator review. Use the repo-local noreply identity if the agent does commit.

## Round 2 delta (2026-12-01, after the first implementation)

Round 1 put the hook on all three successful movie paths. A subsequent finding from the
implementer, verified against `organizer.py:644-682`, closes one real gap:
`organize_movie_extras` returns `{"success": False, "moved": {...}}` when a later extra
fails after earlier extras were already moved. `_file_movie_as_extras_locked` marks those
moved titles COMPLETED with `organized_to` set, then calls `transition_to_failed` — so the
files are genuinely filed but were never queued for encoding. The principal's scope is
**every video Engram successfully organizes**, so a per-file success inside a failed result
must be hooked. This is not a hook on a failed file: only truthy destinations in `moved`
qualify; unmoved files and a crashed organizer (`moved == {}`) still get zero calls.

Required changes, and nothing else:

1. In `_file_movie_as_extras_locked`, build the same de-duplicated, context-bearing target
   list from `moved` before the `if not result["success"]` branch. In that failure branch,
   persist the moved titles' state with `await session.commit()`, await the hook loop for
   those targets (same `asyncio.get_running_loop()` + `asyncio.to_thread` shape as TV and
   the other movie paths), **then** `transition_to_failed`. Leave the success branch's
   existing hook loop and ordering intact; do not call any path twice.
2. Update `test_failed_result_means_no_hook_call` in
   `backend/tests/unit/test_movie_encode_hook.py`: a partial failure now asserts one hook
   call for the moved destination, COMPLETED title state with `organized_to` committed at
   hook time, and final job state FAILED. Keep/add a case with empty `moved` (config error
   or crash) asserting zero hook calls.
3. Do not redo round 1, do not touch the other two movie paths, the TV paths, the helper's
   contract, `encode_hook.py`, or any config. Do not commit. Run the same focused pytest
   command from the Tests section and quote its real summary line.

## Open questions

None. If a genuine ambiguity appears after reading the code, stop and report it instead of
choosing silently.

## Report back

At the end of your JSON result, include:
- the exact files/functions you changed and the final line numbers of each hook call site;
- the exact commands you ran and their real summary lines;
- **anything in this spec you found factually wrong about the code** (wrong line anchor,
  wrong function, wrong result key, missing path, etc.) — refutations are findings to be
  verified, not noise. Do not edit this spec file.
