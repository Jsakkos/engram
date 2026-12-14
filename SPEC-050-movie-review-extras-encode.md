# SPEC-050 — Movie review has no "extras only, keep the feature's absence" path, and the movie review/extras paths never encode

**Status:** open
**Raised:** 2026-11-27 by James (Hermes), on Max's instruction
**Follows:** SPEC-049 (movie rip path now reaches the encode hook)

---

## 1. Context: what happened, measured

A Blu-ray disc (The Matrix, 1999) carries one feature (2h16m, twice — two title playlists) and
three featurettes (2m09s, 2m32s, 2m34s). The intent was: keep the three extras, skip the
features entirely.

Three rip attempts, three losses of the extras. The mechanism, read from the source:

- In `finalization_coordinator.py`, `FinalizationCoordinator.apply_review_batch` documents
  and implements movie review as **single-title**:
  > "Movies stay single-title: each decision runs the proven `apply_review` path."
  > "the first accepted version finalizes the job, so later decisions would run on a
  > non-review job."
- `apply_review` on a movie sets `title.is_extra = False` and finalises, i.e. *Select makes
  this title the feature*. Every other title is then `failed / "Unselected by user"` and its
  rip is deleted by the staging-cleanup handoff.

So a user who wants **the extras but not the feature** has no working path through review.
Sending a batch with `episode_code: "extra"` for the extras and `skip` for the feature does
**not** work: the first decision finalises the job.

There *is* an endpoint for the inverse — `POST /jobs/{id}/review/file-as-extras` →
`organize_movie_extras` — which files **every kept title** under the movie's `Extras/` and
explicitly never touches the movie's own file. "Kept" is defined in
`_file_movie_as_extras_locked` as: not FAILED/SKIPPED/COMPLETED, `matched_episode != "skip"`,
and its source file still exists.

Therefore a workable manual sequence already exists: discard each feature title with
`skip` (which sets `state = FAILED`), then call `file-as-extras`. **This spec does not
replace that; it makes it a supported, tested flow instead of an undocumented trick, and
wires encoding into both paths.**

## 2. The two defects

### 2.1 Encoding is missing on the review and extras paths

SPEC-049 added the encode hook to `_finalize_ripped_movie`. Two movie paths still have none:

| Path | Location |
|------|----------|
| `apply_review` (movie organize, and the post-rip select branch) | `finalization_coordinator.py:1807` |
| `_file_movie_as_extras_locked` → `organize_movie_extras` | `finalization_coordinator.py:2100` |

Consequence: any movie that goes through review — which is *every* movie when
`always_review` is on — is deposited in the curator staging root as an un-encoded H.264
master with no `.engram-av1.json` marker, and the curator has nothing it may file. Extras
filed via `file-as-extras` have the same problem.

### 2.2 "Extras only, skip the feature" is not a supported flow

The sequence in §1 works but is accidental. Nothing documents it, no test covers it, and the
UI's bulk actions do not express it. Worse, an operator who sends the obvious payload
(extras marked `extra`, feature `skip`) silently loses the extras — as happened three times.

## 3. What to change

### 3.1 Encoding on the review path (`apply_review`)

After the movie organize commits and the title states are durable, call
`encode_hook.after_organize` for each file the organize wrote — the feature and each extra —
mirroring SPEC-049's implementation in `_finalize_ripped_movie` exactly:
commit first, then `await asyncio.to_thread(...)`, then re-read the job and skip completion
if it has left ORGANIZING.

Same for the post-rip "file exists" branch that organizes the selected feature.

### 3.2 Encoding on the extras path (`_file_movie_as_extras_locked`)

After `organize_movie_extras` succeeds and the title states are durable, call
`encode_hook.after_organize` for **each** moved file. `result["moved"]` maps source → destination;
use the destinations. Do not encode a file whose move failed.

The job completes only after the encodes return (or fail open) — but the same
SPEC-047 guard applies: re-read the job after the await and do not re-complete it if a
concurrent save moved it on.

Rationale for accepting the wait here rather than fire-and-forget: the job must not be marked
COMPLETED with the encode still pending, or the curator cron can pick up an un-encoded file.
If you find a cleaner way to keep both invariants (completion after encode, no stale
re-complete), report it — but do not silently choose fire-and-forget.

### 3.3 Make "extras only" explicit and safe

Add a defensible guard rather than a new endpoint:

- In `apply_review_batch`'s **movie** branch, when the batch contains **more than one
  decision**, reject with a clear `ValueError` explaining that movie review is single-title
  and naming `file-as-extras` as the way to file extras — instead of silently applying the
  first decision and finalising while discarding the rest. That silent partial application
  is the exact defect that cost three rips; making it loud is the whole point.
- Do **not** change what a single decision does.

If you judge that rejecting is wrong because some caller legitimately sends several movie
decisions, say so with evidence and propose the alternative instead of implementing it.

### 3.4 Do not touch

- `encode_hook.py`, `codec_classifier.py`, the encode policy (AV1 CRF 22 preset 6 DVD,
  classifier for Blu-ray, depth follows source, bwdif deinterlace, frame rate untouched).
- The TV paths, except line shifts.
- `library_tv_path` / `library_movies_path` semantics.
- No `git reset --hard`, no push, no tag. Commit only.

## 4. Tests

Under `backend/tests/unit/`, following existing patterns:

1. `apply_review` (movie, organize success) awaits `after_organize` once per written file.
2. `apply_review` skip branch does not call it.
3. `_file_movie_as_extras_locked` awaits `after_organize` once per successfully moved extra.
4. A failed move in the extras result is **not** encoded.
5. A raising `after_organize` leaves the job COMPLETED and the files in place (fail-open).
6. Ordering: the encode is awaited after the commit that makes the title COMPLETED.
7. `apply_review_batch` with **two** decisions on a movie raises with a message that names
   `file-as-extras`; a single decision still works unchanged.
8. The "extras only" sequence end-to-end at the service layer: skip the feature title, then
   `file_movie_as_extras` files exactly the remaining kept titles under `Extras/` and never
   moves the feature's file.

## 5. Acceptance criteria

- `cd backend && uv sync --frozen && uv run pytest tests/unit/ -q` passes. Quote the summary
  line verbatim. Baseline at the parent commit is 5721 passed, 10 skipped, 1 xfailed —
  confirm with your own run rather than assuming it.
- `git grep -n "after_organize" -- backend/app` shows call sites in `job_manager.py`
  (SPEC-049's) **and** in `finalization_coordinator.py` for both `apply_review` and the
  extras path.
- Report the diff stat, the test summary line, the new call-site line numbers, and anything
  in this spec you found wrong about the code.

## 6. Report back — invitation to refute

§1 and §2 were derived by reading the source tree, but you should re-verify every claim:
especially that `apply_review_batch`'s movie branch really does finalise on the first
decision, and that `_file_movie_as_extras_locked`'s "kept" filter really does exclude
`matched_episode == "skip"`. If either is wrong, the whole diagnosis and the recommended
workaround collapse — say so plainly and stop.
