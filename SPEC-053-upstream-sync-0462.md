# SPEC-053 — Bring upstream v0.46.1/v0.46.2 into the fork's `main`

**You are implementing this spec. Read it fully, merge in this repository, run the gates, and commit. Do not push, tag, deploy, or open a PR.**

## Context

The principal asked to sync the fork with upstream **before deploying** the review-Process fix. The
fork's `main` (`b2880a9`) is 78 commits ahead of upstream and 17 behind; upstream's tip is
`d71887c24e531ec76e85b0a8e40f478cc1de668d` (`chore: release v0.46.2`). Merge base is `8005a1d`.
A trial merge produced two textual conflicts:

- `backend/app/core/organizer.py`
- `backend/app/services/finalization_coordinator.py`

Upstream also changed, without textual conflict, files that carry fork features:
`job_manager.py`, `review_operation.py`, `ReviewQueue.tsx`, the `ReviewQueue/*` components, and
several test files. A clean merge is **not** proof that both feature sets survived.

## Deliverables

### D1 — Merge upstream into this branch

`git merge --no-ff d71887c24e531ec76e85b0a8e40f478cc1de668d` (use the SHA, not a moving ref).

Preserve **both** sides:

- Fork: chunked verified `move_media_file` with byte-accurate progress; the post-organize encode
  hook on movie and TV paths; `move_progress` reporters; the non-blocking review operation
  (`POST /process`, `GET /operation`, `operation_progress`), Process status bar and Debug panel;
  SPEC-047 concurrent-save guards; always_review hold.
- Upstream: all v0.46.1/v0.46.2 fixes — naming placeholders, MakeMKV names and Flatpak path,
  chmod refusal on NAS libraries, TheDiscDB remap/contradiction review, TVDB key removal, FFmpeg
  folder on PATH, portrait dashboard, Play All on TV→movie correction, `/brand` serving, lock-file
  maintenance, and dependency changes.

For each conflicted region, read the surrounding code on both sides and combine the behaviours.
In particular check for duplicated encode loops or duplicated progress reporters in the merged
organizer/finalization paths — earlier lineage merges silently doubled an encode loop that git had
merged cleanly. Do not drop a fork feature to resolve a conflict; if genuinely irreconcilable, keep
both behind a conservative condition and record the ambiguity.

### D2 — Verify, then commit

Quote real summary lines for:

```
cd backend && uv sync --frozen && uv run pytest tests/unit/ -q
cd frontend && npm run test:unit
cd frontend && npm run build
```

Also assert in the merged tree (grep or a small probe) that these symbols still exist:
`operation_progress`, `POST /process` route, `move_progress`, `file_movie_as_extras`,
`_encode_and_still_organizing` (or the fork's encode-hook helper by its actual name). If upstream
renamed a symbol, follow the rename and verify the call sites; report the change.

Re-derive the baseline from the pre-merge commit if a failure looks new. Fix only failures your
merge introduces; do not paper over unrelated pre-existing failures. Commit the merge with
`merge: upstream v0.46.2 into fork main (SPEC-053)`. **Do not push, tag, deploy, or open a PR.**

### D3 — Do not touch

- Untracked `SPEC-ENC-01.md` and `frontend/shot_deployed.cjs` are prior work — leave them alone.
- No force-push, no `reset --hard`, no history rewrite, no tag pushes, no deploy.
- No unrelated reformatting.

## Report back

Report the merge commit SHA, how each conflict was combined, the three gate summary lines, the
symbol-presence checks, and anything in this spec you found wrong about the code — especially
upstream's changed call shapes or assumed symbol names. Name any behaviour you deliberately left on
the upstream side and why.
