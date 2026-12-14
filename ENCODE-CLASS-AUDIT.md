# Engram classifier ladder audit — hardware encoding (2026-12-02)

Scope: every class in `codec_classifier.py`, judged against the actual hardware gate
`encode_hook._hardware_ineligible()` and plan constructors in the tree at merge commit
`7ce75640` (= deployed fork.9 encode code + upstream v0.46.0). The fork's encode files have
zero diff from the deployed state.

## The gate (what actually decides hardware)

`_hardware_ineligible(plan)` returns None (hardware-eligible) only when ALL hold:
1. a classifier plan exists and `ENGRAM_CODEC_CLASSIFIER != 0`;
2. `plan.codec == "av1"` (hevc / none are refused);
3. `plan.hdr` is False (av1_vaapi cannot write mastering-display / content-light);
4. effective `film-grain == "0"` (synthesis is SVT-only);
5. a CRF exists to map.

`_vaapi_video_args` prepends the plan's own filters to `format=<nv12|p010>,hwupload`, so a
CPU deinterlace filter (bwdif / IVTC) is preserved ahead of the hardware upload. `ENGRAM_ENCODE_HWACCEL=1`
only *permits* hardware; the gate still decides per plan.

## Per-class verdicts

| Class | Codec | Grain | HDR | Gate | Verdict |
|---|---|---|---|---|---|
| `passthrough` | none | — | — | n/a | **Exception by design** — file left byte-for-byte; no encode exists. Not a hardware question. |
| `live_action_clean` | av1 | 0 | no | PASS | **Hardware, deployed & proven** (SPEC-048). Log: `encoder=av1_vaapi (hardware)`. |
| `animation` | av1 | 0 | no | PASS | **Hardware by code** — no change needed. Not yet separately A/B'd; flat/anime content untested on this box. |
| `interlaced` | av1 | 0 | no | PASS | **Hardware by code** — bwdif/IVTC runs CPU-side, then hwupload. Deinterlaced hardware path not yet measured on a real 1080i source. |
| `live_action_grainy` | hevc (x265) | n/a | no | FAIL (codec) | **Documented exception pending principal** — see below. |
| `hdr` | av1/x265 | 4 or 0 | yes | FAIL (hdr) | **Documented exception** — see below. |

## Exceptions requiring principal approval

### `live_action_grainy` — keep x265 unless the regrain route wins a fair A/B
Evidence already gathered (encode-bench.md): on a 30 s 720p Star Wars grainy cut, software
x265 CRF21 slow and hardware `hevc_vaapi` CQP22 were objectively tied (SSIM ≈0.981, PSNR ≈44.3
vs 44.4 dB), but the principal saw **visible grain loss** on hardware — and his real-client
verdict outranks the metric tie. HEVC VAAPI has no grain option in ffmpeg 7.1.5. The viable
hardware route is hardware AV1 + post-encode regrain (grav1synth `diff` → `regrain check --fix`
→ `regrain apply`): measured clean dav1d decode, grain visibly restored, and ~10x faster with a
reusable table. Not yet compared against x265 on three titles at matched quality/size — that is
step 2 of the remaining mission and needs the principal's visual call. **Until then: keep x265.**

### `hdr` — hardware path not viable here, and class is unreachable
`av1_vaapi` cannot write mastering-display / content-light; `hevc_vaapi` Main10 could carry bit
depth but the metadata path is unvalidated. More fundamentally, Max rips DVD/BD only, never 4K,
and standard Blu-ray is SDR by spec — so no source in this library probes `smpte2084` /
`arib-std-b67`. The class never fires on real input. **Documented exception: no code change;
revisit only if 4K/UHD ripping enters scope (explicit principal order).**

## What is already done vs. what needs evidence

- Done: `passthrough` (design), `live_action_clean` (deployed, proven), `animation` + `interlaced`
  (gate passes; code path live).
- Needs principal decision: `live_action_grainy` exception vs regrain implementation.
- Needs evidence only (no code change to land): animation and deinterlaced hardware paths on real
  content, if the principal wants them verified beyond the gate.

## Definition-of-done status
Every class now has either a working hardware ladder (clean, animation, interlaced) or a
documented, evidenced exception awaiting principal approval (grainy, hdr). Tests pass; image
published and deployed; production log shows `encoder=av1_vaapi (hardware)`.
