# SPEC-049 — Movie path never reaches the encode hook

**Status:** open
**Raised:** 2026-11-27 by James (Hermes), on Max's instruction ("look why the curator encoding ladder haven't been triggered")
**Severity:** high — every movie on this pipeline ships as an un-encoded 30–40 GB H.264/VC-1 MakeMKV master, silently.

---

## 1. The measured fault

Evidence read from the running container (CT111, image `v0.45.2-fork.8`, started 2026-11-25T19:35:23Z):

```
$ docker exec engram sh -c 'grep -rn "after_organize" /app/app --include=*.py'
/app/app/services/finalization_coordinator.py:2445:  encode_hook.after_organize,
/app/app/services/finalization_coordinator.py:2732:  encode_hook.after_organize,
```

Two call sites, and **both are TV-only**:

| Site | Enclosing function |
|------|--------------------|
| `finalization_coordinator.py:2445` | `_finalize_tv_if_resolved` (defined 2256) |
| `finalization_coordinator.py:2732` | `process_matched_titles` (defined 2585) |

The movie tail has none:

```
$ docker exec engram sh -c "sed -n '4336,4645p' /app/app/services/job_manager.py | grep -n 'encode\|after_organize'"
>>> NO encode / after_organize reference in _finalize_ripped_movie
```

`_finalize_ripped_movie` (`job_manager.py:4337`) calls `movie_organizer.organize` /
`organize_movie`, commits, transitions the job to COMPLETED — and returns. There is no
encode step anywhere on the movie path.

**Corroborating log evidence.** In a 40-hour window covering two movie jobs (15 and 17,
both `content_type: movie`), the container log contains **zero** `Encoding hook:` lines
and zero `codec_classifier: class=` lines. The hook is enabled
(`ENGRAM_ENCODE_HOOK=1`), the publish dir is set
(`ENGRAM_ENCODE_PUBLISH_DIR=/media/_staging/engram_av1`), the classifier is not disabled
— configuration is correct. The code simply never gets called.

**Result on disk.** Job 17 left
`/media/_staging/engram_completed/The Matrix (1999)/The Matrix (1999) {edition-Theatrical}.mkv`
as a 32.97 GB h264 1080p MakeMKV bitstream. No `.engram-av1.json` marker was written.
The curator, which only files finished encodes, therefore has nothing to file.

## 2. What must change

Add the same post-organize encode step the TV path already has, to the **movie** path,
without disturbing the TV paths, the skip branch, the FILE_EXISTS branch, or the
`extras_policy` handling.

### 2.1 Placement

In `backend/app/services/job_manager.py`, inside `_finalize_ripped_movie`, in the
success branch (the `elif organize_result["success"]` arm), immediately after the
commit that marks the title COMPLETED.

Follow the TV pattern exactly (see `finalization_coordinator.py:2439-2450`):

1. Capture the organized path into a local (`_encode_pending = organize_result.get("final_path")`).
2. `await session.commit()` **before** the encode, so title state is durable.
3. Then, and only then:
   ```python
   if _encode_pending:
       _encode_loop = asyncio.get_running_loop()
       await asyncio.to_thread(
           encode_hook.after_organize,
           _encode_pending,
           context=_encode_context(job, disc_title),   # or equivalent movie context
           loop=_encode_loop,
       )
       _encode_pending = None
   ```

The ordering is load-bearing: a Blu-ray encode can run 8–20 hours on this box. Holding
the session across it reproduces the SPEC-047 bug (title left at REVIEW with a stale
`file_exists` flag).

### 2.2 Context object

`_encode_context(job, disc_title)` lives in `finalization_coordinator.py:41`. It builds
the Engram identification context (series/season/episode/title) that the classifier takes
as a **hint only**. For movies it must supply the film title, year and TMDB id, and must
not raise when season/episode are null. If reusing it verbatim is awkward from
`job_manager`, extract a movie-safe helper — but do not fork the logic into a second
divergent copy.

### 2.3 Extras

`after_organize` must be called for **each** file the organize actually wrote, including
extras, if and only if the TV path's equivalent behaviour says so. Read the TV path and
mirror it. Do not invent per-line behaviour; state in your report what the TV path does
for extras and copy that decision.

Do **not** call the hook when:
- `organize_result.get("skipped")` is true (the "skip" branch — library copy kept, rip
  left in staging),
- the result is `FILE_EXISTS` (job parks in review),
- `organize_result["success"]` is false.

### 2.4 Guard against encode-suppresses-completion

The TV paths already guard: after the long encode await, re-read the job and bail if it
has left ORGANIZING or is already COMPLETED (SPEC-047). The movie path needs the
equivalent guard around the new await, because the same concurrent-save hazard applies
(§5.9 of the ops notes: `POST /review` blocking across the organize; a 504 in the client
while the server keeps working).

## 3. Tests

Add unit tests under `backend/tests/unit/`, following existing patterns:

1. **Movie happy path calls the hook.** `_finalize_ripped_movie` with a successful
   organize → `encode_hook.after_organize` is awaited exactly once with the organized
   `final_path`.
2. **Skip branch does not call it.** `organize_result={"skipped": True}` → hook never
   called, job completes as today.
3. **FILE_EXISTS branch does not call it.** → hook never called, job parks in REVIEW.
4. **Failure branch does not call it.** `success=False` → hook never called.
5. **Hook raising does not fail the job.** `after_organize` is documented *fail-open*;
   assert an exception from it leaves the job COMPLETED and the file in place.
6. **Ordering.** Assert the encode is awaited *after* the `session.commit()` that sets
   title COMPLETED — e.g. via call order on a mock session.

Do not weaken or delete existing TV-path tests.

## 4. Scope discipline

- Do **not** touch the TV call sites at 2445 / 2732 beyond moving line numbers.
- Do **not** change `encode_hook.py`, `codec_classifier.py`, or the encode policy
  (rulings 5–7: DVD AV1 CRF 22 preset 6; Blu-ray by classifier; depth follows source;
  bwdif deinterlace; never change frame rate).
- Do **not** change the `library_*_path` values (they point at the curator staging root
  by design, ruling 2).
- Do **not** `git reset --hard`, do not push, do not tag. Commit only.
- Keep the diff minimal and reviewable.

## 5. Acceptance criteria

- `cd backend && uv sync --frozen && uv run pytest tests/unit/ -q` passes; quote the
  summary line verbatim in your report.
- `grep -rn "after_organize" backend/app --include=*.py` shows a **third** call site in
  `job_manager.py::_finalize_ripped_movie`.
- The six tests above exist and pass.
- Report back with: the exact diff stat, the test summary line, the new call site's line
  number, and anything you found that contradicts the premises of this spec — including
  my line numbers, which were read from the deployed image and may differ from the
  source tree.

## 6. Report back — invitation to refute

Several statements above were derived by grepping a deployed container image, not the
working tree. Line numbers will be off. If you find that the movie path *does* reach the
hook by a route I missed (a decorator, an event hook, a websocket-driven sweep), say so
plainly and stop work — that changes the whole diagnosis. Read the files; do not trust
this document's coordinates.
