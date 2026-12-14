# SPEC-050 — resolve the v0.46.0 merge while preserving the encode fork

## Goal

Finish the in-progress merge of upstream `v0.46.0` (`8005a1d3`) into
`merge/upstream-046` (based on `9255104a`, the deployed fork.9 state). Exactly two files have
conflict markers. Resolve them, run the full suite, verify the encode-domain invariants below,
and commit the merge. This is a merge-resolution task only — no new features, no deploys.

## State you will find

`git status` shows a merge in progress (`MERGE_HEAD` = `8005a1d3`), most upstream changes staged,
and two unmerged paths:
- `backend/app/matcher/asr_models.py`
- `backend/app/matcher/llm_episode_matcher.py`

All other files auto-merged, including `finalization_coordinator.py`, `job_manager.py`,
`ai_client.py`, `Dockerfile`, `docker.yml`, and every encode test.

## Exact resolutions (verified against the code before writing this spec)

### 1. `backend/app/matcher/asr_models.py` imports (conflict at the import block)

Take the UNION of both sides:
```python
import hashlib
import functools
import json
import os
import re
```
Fork's `hashlib` (line ~837 `hashlib.sha256`), `json` (~836 `json.dumps`), `os` (~548
`os.environ`), and `re` (~53 `_BEARER_RE`) are all still used in the merged file. Upstream's
`functools` is used at `@functools.cache` (~882). Keep every one; order is cosmetic but put
`functools` with the stdlib imports. Do not drop either side.

### 2. `backend/app/matcher/llm_episode_matcher.py` — two conflicts

**(a) imports:** take the union:
```python
from app.core.ai_client import (
    LOCAL_COMPLETION_MAX_TOKENS,
    LOCAL_PROVIDERS,
    complete_json,
    resolve_ai_base_url,
)
```
`LOCAL_COMPLETION_MAX_TOKENS` is upstream's new named constant; `resolve_ai_base_url` is the
fork's provider-aware resolver. Both are needed.

**(b) `complete_json(...)` call:** adopt upstream's constant but KEEP the fork's base-URL
resolver:
```python
max_tokens=LOCAL_COMPLETION_MAX_TOKENS if ai_provider in LOCAL_PROVIDERS else 512,
base_url=resolve_ai_base_url(ai_provider, ai_local_base_url, ai_custom_base_url),
```
Why: `LOCAL_COMPLETION_MAX_TOKENS = 4096` in the merged `ai_client.py:156`, identical to the
fork's former hardcoded `4096` — no behaviour change. But upstream's `base_url=ai_local_base_url`
would silently break custom-provider routing: `ai_custom_base_url` is still referenced in 12+
merged files (config models, routes, validation, identification_coordinator, curator, etc.),
and `resolve_ai_base_url` is the only thing that selects it for `CUSTOM_PROVIDERS`. Do NOT take
upstream's `base_url=ai_local_base_url`.

After editing, `grep -n '^<<<<<<<\|^=======\|^>>>>>>>'` over the whole repo must return nothing.

## Invariants to verify (all must hold after resolution, before committing)

Encode domain must be byte-identical in intent to the deployed fork.9 state:
1. `grep -rn 'encode_hook.after_organize' backend/app --include=*.py | wc -l` = **6**
2. `backend/app/services/codec_classifier.py` still has `film-grain=0` for `live_action_clean`
   (`_av1_base(res, grain=0, vb_strength=2)` at the clean branch, ~674).
3. `Dockerfile` still contains the `ARG TARGETARCH` guards from SPEC-049 (6 occurrences of
   `TARGETARCH`), and `libigdgmm12` is still behind the amd64 conditional.
4. `ENGRAM_ENCODE_PUBLISH_DIR` still present in `encode_hook.py`.
5. `backend/app/core/ai_client.py` has BOTH `def resolve_ai_base_url` and
   `LOCAL_COMPLETION_MAX_TOKENS`.

## Verification

1. `cd backend && uv sync --frozen && uv run pytest tests/unit/ -q` — quote the exact summary
   line. The pre-merge baseline at `9255104a` was `5803 passed, 10 skipped, 1 xfailed`; this
   merge legitimately adds upstream tests, so a HIGHER count is expected. Report failures and
   skips honestly; do not "fix" tests to hit a number. If a failure is caused by the merge, fix
   it as part of this task; if it is pre-existing flakiness, say so with evidence.
2. `git diff --check` — no whitespace errors in the resolved files.
3. Each invariant above with real output.

## Commit rule

Complete the merge with ONE commit on the current branch `merge/upstream-046`, using the repo's
configured noreply identity (`8040628+mliradelc@users.noreply.github.com`). Commit message should
state it merges upstream v0.46.0 and resolves the two matcher conflicts. The spec file itself may
be included in the commit. Do NOT push, tag, force-move any tag, deploy, recreate any container,
or touch CT111. Do NOT run `git reset --hard` (it would delete fork commits). If anything is
unclear or an invariant cannot be met, STOP and report rather than guessing.

## Report back

Quote: the merge commit hash, the exact pytest summary line, all five invariant outputs, and
anything in this spec you found to be wrong about the code (especially the cited line numbers).
