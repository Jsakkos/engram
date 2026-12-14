# SPEC-054 — Review: discard a copyright-loop title with a recorded reason

Status: draft by orchestrator, 2026-12-09. Branch `feat/review-copyright-loop-discard`,
base `1bd144e` (upstream v0.46.2 sync on fork main). Implementer: Claude Code.

## Problem

Some discs carry an anti-piracy "copyright warning" loop: a short video track with
no audio, white lettering on a black background, repeated in several languages.
Live example: job 41 and job 42 (2001: A Space Odyssey, 1968), title index 1,
330 s, 209,983,488 bytes, no `matched_episode`.

Today the reviewer has two choices, neither of which says what the title was:

- **Discard** (trash icon, `Inspector.tsx`): sends `episode_code: "skip"`, state becomes
  `FAILED`. Nothing records why.
- **Skip** (`SkipForward` icon): removes the selection and leaves the title unresolved.

The reviewer cannot tell a copyright loop from any other discarded title, in the
list or after a reload, and the reason is lost.

## Behaviour

1. **Review Inspector** gets a third action button, "Copyright loop", next to
   Discard. Clicking it sets the title action to `copyright`, the selection to
   `skip` (same save semantics as Discard), and sends `discard_reason: "copyright_loop"`
   with the decision.
2. **Keyboard:** `c` marks the selected track as a copyright loop. Add it to
   `resolveReviewKey` and `REVIEW_SHORTCUTS` in `keymap.ts`, following the one-shot
   rule the existing `e` and `s` keys use (ignored on `repeat`).
3. **Track list label:** `TitleList.tsx` `assignmentLabel` shows `copyright loop`
   instead of `discarded` when the title carries the reason. This must hold for
   the live selection state and after a reload. After a reload, read the reason from
   the server's `match_details` (see 5).
4. **API:** the single `POST /api/jobs/{id}/review` and each decision in
   `POST /api/jobs/{id}/review/batch` accept an optional `discard_reason`.
   - Allowed values: exactly `"copyright_loop"`. Any other string returns HTTP 422.
   - Valid only with `episode_code == "skip"`. Any other pairing returns HTTP 422.
5. **Storage:** no DB migration. On a discard with a reason, merge
   `"discard_reason": "copyright_loop"` into the title's existing `match_details`
   JSON. Keep every existing key (the score breakdown). If `match_details` is
   null or not valid JSON, write `{"discard_reason": "copyright_loop"}`. The state
   stays `FAILED`, exactly as today.
6. **Movie discs:** `apply_review` returns right after a `skip` on a movie, so the
   job stays in review. Discard the loop in its own single-title request. Never put
   it in a batch that also selects the feature, because `apply_review_batch` allows
   only one decision on a movie (see the docstring at `apply_review_batch`).
7. **Not filed:** a discarded loop is never organized, and never becomes an extra.
   When the feature is later selected, the existing cleanup of unselected rip files
   removes it along with the other cuts. Verify this, don't assume it.
8. **TV discs:** the same action works on TV titles with the same semantics
   (`FAILED`, not filed). No other TV behaviour changes.
9. **Out of scope:** automatic detection (no audio + short duration hint),
   auto-discard of any kind, history/AmendTitleModal changes, DB migration.
   Nothing may be discarded without the reviewer's click.

## Files (line numbers from HEAD `1bd144e`; re-derive them, they are approximate)

Frontend, under `frontend/src/`:
- `components/ReviewQueue/Inspector.tsx`: `TitleAction` type (~line 30); action buttons (~lines 503–517).
- `components/ReviewQueue/utils.ts`: a second `TitleAction` type (~line 162). Keep it in sync with Inspector.
- `components/ReviewQueue/TitleList.tsx`: `assignmentLabel` (~line 27).
- `components/ReviewQueue/keymap.ts`: `resolveReviewKey`, `REVIEW_SHORTCUTS`.
- `components/ReviewQueue.tsx`: `handleTitleAction` (~line 603); `handleSaveMovie` (~line 1123), which posts to `/review`. Find the batch save call site by grepping for `review/batch`, and cover it too.
- `types/index.ts`: add `discard_reason` to the title or decision types if the code needs it.

Backend, under `backend/app/`:
- `api/routes.py`: request models (~lines 431–447, `ConflictResolution`, `ReviewDecision`, and the single-review model. Confirm which model `/review` at ~line 1782 uses); `/review/file-as-extras` (~line 1820); `/review/batch` (~line 1842).
- `services/finalization_coordinator.py`: `apply_review` (~line 1869); `_tv_skip_as_discard` and `_apply_decision_fields` (~lines 2327–2410); `apply_review_batch` (~line 2666).
- `services/finalization_coordinator.py` already has a JSON merge precedent: `_organize_failure_details`. Reuse its approach.

Tests: a new `backend/tests/unit/test_copyright_loop_discard.py`, or add to
`test_review_operation.py`. Frontend: `Inspector.test.tsx`, `TitleList.test.tsx`, `keymap.test.ts`.

**Do not modify:** encode code, `job_manager.py` (beyond what the reason needs in a response),
`organizer.py`, `job_state_machine.py`, the SPEC-046 movie gate, the SPEC-047 sweep guards,
or the existing Discard and Skip semantics.

## Tests required

Backend:
- T1 discard with reason: state `FAILED`, `matched_episode == "skip"`, `match_details` has
  `discard_reason == "copyright_loop"`, and prior score keys are preserved.
- T2 discard without reason: no `discard_reason` key is written. Behaviour is unchanged.
- T3 validation: unknown reason string → 422; reason with `episode_code != "skip"` → 422.
- T4 movie: discard the loop, then select the feature via `/review`. The loop must not
  be filed into `Extras/` and must not be in the kept-extras set.
- T5 batch: a decision in `/review/batch` accepts and records `discard_reason`.

Frontend:
- F1 Inspector renders a "Copyright loop" button; clicking it calls `onAction('copyright')`.
- F2 `TitleList` shows `copyright loop` for `skip` + reason, and `discarded` for `skip` alone.
- F3 keymap: `c` → `{type: 'copyright'}`; `repeat` is ignored; Ctrl+C is not a shortcut.
- F4 `handleTitleAction('copyright')` sets selection `skip` and the reason, and the save payload includes `discard_reason`.

## Verification (the implementer runs these and quotes the output)

```
cd backend && uv sync --frozen
uv run pytest tests/unit/ -q -x          # full suite; quote the summary line
uv run ruff check <changed .py files>
uv run ruff format --check <changed .py files>
cd ../frontend && <the test and typecheck scripts from package.json>
git show --stat HEAD
```

The full suite must show no failures, and the new tests must be included. The baseline is
the count at the current HEAD: run it once before changing anything and record it.

## Constraints

- Keep the existing Discard and Skip buttons and their semantics unchanged.
- No DB migration.
- `discard_reason` is an allowlist. Never store free text from the client.
- Commit only. Do not push, do not tag. The orchestrator verifies, tags and deploys.
- Commit under the repo's configured identity.

## Report anything in this spec you found to be wrong about the code

Verify each of the following and report any that differ:
1. The `TitleAction` duplication (Inspector and utils.ts). If the two types have
   drifted, say which is authoritative.
2. Which request model `/review` uses, and whether `/review/batch` decisions use the same model.
3. Whether `match_details` is always a string or can be a dict in any path.
4. Whether a reloaded page can get the discard reason from the server today. If the
   title payload lacks `match_details`, say so and propose the minimal payload change.
5. Whether a movie with a skipped first title and then a `/review` feature selection
   really leaves the loop unfiled. Cite the code path.

Fold corrections into the implementation and list each one in the final report.
