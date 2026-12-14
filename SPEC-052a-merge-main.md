# SPEC-052a — Merge `main` into the review-status lineage

**You are implementing this spec. Read it fully, do the work in this repository, run the gates, and commit. Do not push. Do not open a PR.**

## Context

The principal approved this branch plan: the new work is based on the deployed feature lineage
(`feat/review-process-status-debug`, HEAD `0190dac`, whose ancestors carry SPEC-048 move progress,
SPEC-049 movie encode hook and SPEC-050 movie review fixes), and the fork's `main` (
`5d2430e4c535ec70760a97d84dce3de38b0674bd`) must be merged **into this branch** so the eventual PR
to `main` is conflict-free. `git merge-base` is `c7b52da`; main is 34 commits ahead, 14 behind.

A trial merge produced exactly 5 conflicting files:

- `CLAUDE.md`
- `backend/app/services/finalization_coordinator.py`
- `backend/app/services/job_manager.py`
- `backend/tests/unit/test_movie_encode_hook.py` (add/add)
- `frontend/src/components/ReviewQueue.tsx`

## Deliverables

### D1 — Perform the merge

`git merge --no-ff 5d2430e4c535ec70760a97d84dce3de38b0674bd` (use the SHA, not a stale branch name).

Resolve each conflict by **combining both sides**. This is a promotion of two independent
linesages, not a choice between them:

- Keep every fork-side feature: chunked verified `move_progress` in `organizer.py` and its
  reporters, movie post-organize encode hook, movie review/file-as-extras rules, deduped review
  sweeps, and the review-page progress UI (`MoveProgressPanel`, `moveGrace`, `move` state).
- Keep every main-side change: upstream v0.46.0 (including SQLAlchemy 2.1 changes), SPEC-051
  source-volume image notes, arm64 Docker fix, live-action clean hardware ladder, and upstream's
  newer review/AI fixes.
- `backend/tests/unit/test_movie_encode_hook.py` is add/add: retain the union of both test classes
  (rename any duplicate test/function names rather than dropping coverage).
- `frontend/src/components/ReviewQueue.tsx` is the largest conflict: preserve upstream's newer
  behaviour AND the fork's `MoveProgressPanel`, `moveGrace`, `isProcessing`, `submitPendingSelections`
  and Process-button flow. Read the whole conflicted regions before editing; do not pick a side.
- `CLAUDE.md`: merge the documentation sections; keep both sets of project rules. Resolve
  contradictions by keeping the newer statement only when it describes the same subsystem.

If a conflict resolution is genuinely ambiguous, keep both behaviours behind a conservative
condition and record the ambiguity in your report — never silently delete a feature.

### D2 — Verify, then commit

Gates (quote the actual summary lines in your report):

```
cd backend && uv sync --frozen && uv run pytest tests/unit/ -q
cd frontend && npm run test:unit
cd frontend && npm run build
```

Re-derive the passing-test baseline from a run at the pre-merge HEAD if a failure looks new; do not
pad counts and do not "fix" unrelated pre-existing failures. If the build or a gate fails because
of a merge resolution you made, fix your resolution and re-run. Commit the merge with a message
like `merge: main (upstream v0.46.0 + SPEC-051) into review-status lineage`. **Do not push.**

### D3 — Do not touch

- Untracked files `SPEC-ENC-01.md` and `frontend/shot_deployed.cjs` belong to prior work: leave them
  byte-identical and untracked.
- No new tags, no `git push`, no PR, no deploy, no changes to files outside this repository.
- Do not reformat whole files; keep the diff limited to conflict resolution.

## Report back

Report: the merge commit SHA, each conflict file and how you combined it, the three gate summary
lines, and anything in this spec you found to be wrong about the code (especially conflict
predictions, test commands, or assumed file paths). Treat a substantive correction as a finding,
not noise.
