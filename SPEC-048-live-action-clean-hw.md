# SPEC-048 — run `live_action_clean` on the hardware AV1 ladder

## Goal

Make the `live_action_clean` codec class use `av1_vaapi` (the existing hardware ladder) as its
primary encoder, with the same quality mapping used in the 2026-12-01 principal-approved bench:
CRF 24 -> `vaapi_quality(24)` = CQP 75, `CQP` rate control, pinned I/B q-factors, `format=nv12,hwupload`
for 8-bit sources (`p010` for 10-bit), no film-grain synthesis. The existing `libsvtav1`
fallback must stay live. No other class changes behaviour.

Evidence: a 30 s action segment of The Matrix (1920x1080, 8-bit, 24 fps) encoded with the current
software plan (CRF 24 preset 6, `film-grain=4`) scored SSIM 0.9744 / PSNR 43.66 dB at 105.0 MB
and took 104.34 s; the hardware plan scored 0.9658 / 42.46 dB at 79.4 MB in 10.23 s, both under
CPU contention. The principal compared the two encodes and a master cut in a wipe/slider tool and
reported the difference imperceptible. His verdict overrules the metric gap for this class.

### Non-goals

- Do not change `interlaced`, `animation`, `live_action_grainy`, `hdr`, or `passthrough`.
- Do not change the CRF, preset, resolution, bit-depth, deinterlace or frame-rate rules.
- Do not weaken `_hardware_ineligible`: a plan that *requires* `film-grain > 0` must still be
  refused by hardware rather than having the parameter silently dropped.
- Do not change `_legacy_video_args` or the `ENGRAM_CODEC_CLASSIFIER=0` kill switch.
- Do not change `_vaapi_video_args`, `vaapi_quality`, the ladder order (normal probe then
  `-low_power 1`), the encode slot, markers, publish paths, DB, matcher or API.
- Do not deploy, restart a container, or touch CT111. This spec is code + tests + commit only.
- Do not edit historical specs (`SPEC-codec-classifier.md`, `SPEC-gemini-fixes.md`,
  `GEMINI-REVIEW-ADJUDICATION.md`) — they record past decisions.

## Files that may change

1. `backend/app/services/codec_classifier.py` — the `live_action_clean` branch and its
   module docstring sentences describing clean live-action grain.
2. `backend/app/services/encode_hook.py` — module docstring sentences about hardware
   eligibility / calibration only. No executable code changes.
3. `backend/tests/unit/test_codec_classifier.py` — assertions that pin clean-class grain.
4. `backend/tests/unit/test_encode_hook_hwaccel.py` — eligibility cases and the new
   end-to-end hardware assertion for `live_action_clean`.
5. `CODEC-CLASSIFIER.md` — the `live_action_clean` row only.
6. `BUILD-NOTES-ENC-01.md` — the "Which classes are eligible today" paragraph only.

Anything else needs a spec amendment first. Do not touch compose files, Dockerfile, DB code,
api routes, or any file outside this list.

## Why these files

`codec_classifier.plan_for_class()` builds `CodecPlan` objects; `encode_hook._hardware_ineligible()`
reads `plan.svt_required`/`svt_optional` and refuses hardware when effective `film-grain != "0"`.
`_hardware_video_args()` then builds the VAAPI arguments for eligible plans, and
`transcode_file()` runs hardware first with a libsvtav1 retry. Therefore changing only the
`film-grain` value in the `live_action_clean` plan makes that class hardware-eligible without
touching the ladder. Verified anchors in this tree: `codec_classifier.py:457` (film-grain inside
the shared `_av1_base()` helper), `:652` (HDR branch — do not change), `:668` (live_action_clean
branch), and `encode_hook.py:1271` (the eligibility gate). The implementer corrected the draft's
line numbers; no `film-grain` emitter sits at 454.

## Interface contract

No signature or return-shape changes. `CodecPlan` keeps its fields; `plan_for_class`, `_hardware_video_args`,
`_hardware_ineligible`, `transcode_file` and `after_organize` keep their signatures. `grain_ok`
stays in scope for the HDR branch. Output codec name remains `"av1"`.

## External API contract

None. No endpoint, request body or response shape changes.

## Config wiring

No new env vars. `ENGRAM_ENCODE_HWACCEL=1` is already set in the deployment's compose
`environment:` block; `ENGRAM_ENCODE_HWACCEL=0` must still force CPU. Do not edit env files.

## Correctness traps

- Changing `grain_ok` itself would also affect HDR — it must remain as-is; change only the
  `live_action_clean` call's `grain=` argument.
- Do not delete `film-grain=0` / `film-grain-denoise=0` from the plan: the CPU fallback must
  still emit them, and the hardware gate must still be able to inspect them.
- Do not replace `_hardware_ineligible`'s grain check with a blanket allow: the synthetic
  `film-grain=4` plan test must still be rejected.
- The 8-bit vs 10-bit surface format and the CRF->CQP mapping are already correct; do not
  hardcode CQP 75 or `nv12` in a new place.
- The full unit suite takes about six minutes; use a background launch with a log file if the
  terminal cap is shorter, and report honestly if it could not run.

## Tests (all hermetic; no GPU or real ffmpeg required)

1. `test_class_table_matches_documented_settings`: clean HD plan keeps `("av1", 24, "6")`
   and now requires `film-grain == "0"`.
2. `test_uhd_av1_has_no_grain_synthesis_but_hd_does` (rename or rewrite to match fact):
   sd/hd/uhd `live_action_clean` all require `film-grain == "0"`; the old "hd does" claim is gone.
3. `test_hardware_eligibility`: `live_action_clean` sd/hd/uhd now `True`; HDR and
   `live_action_grainy` stay `False`; a synthetic plan with `film-grain=4` stays `False`.
4. Replace `test_film_grain_reason_is_named` and `test_film_grain_plan_stays_on_cpu_even_with_hwaccel_on`
   with equivalents built from a synthetic grain-bearing `CodecPlan` (or an equivalent covariant
   plan) so the "required grain is never dropped on hardware" contract stays covered.
5. New end-to-end test: with `ENGRAM_ENCODE_HWACCEL=1` and a `live_action_clean` HD plan,
   `after_organize` issues exactly one encode whose `-c:v` is `av1_vaapi`, whose `-vf` is
   `format=nv12,hwupload`, whose `-rc_mode` is `CQP`, whose `-global_quality` equals
   `vaapi_quality(24)`, with no `-svtav1-params`, and logs `encoder=av1_vaapi (hardware)`.
6. With `ENGRAM_ENCODE_HWACCEL=0`, the same plan still encodes on `libsvtav1` and its
   `-svtav1-params` contains `film-grain=0`.
7. Existing fallback tests (`test_unusable_hardware_falls_back_to_libsvtav1`,
   `test_failed_hardware_encode_is_redone_on_libsvtav1`) remain unchanged and passing.
8. `cd backend && uv sync --frozen && uv run pytest tests/unit/ -q` — no new failures.

## Acceptance (orchestrator will run)

```bash
cd /home/hermes/.hermes/engram-enc/src
git status --porcelain
git show --stat HEAD
cd backend && uv sync --frozen && uv run pytest tests/unit/ -q
grep -n 'live_action_clean' CODEC-CLASSIFIER.md BUILD-NOTES-ENC-01.md
```

## Commit rule

Commit production code, tests and docs together in one commit on the current branch
(`enc-01/trixie-vaapi`). Use the repository's configured noreply identity; if unset, set it
locally to `8040628+mliradelc@users.noreply.github.com` before committing. Do not push, tag or
deploy. Report the commit hash, the exact test summary line, and any claim in this spec you found
to be wrong about the code (especially line numbers and class names).
