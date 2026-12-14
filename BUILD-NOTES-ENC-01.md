# BUILD-NOTES — SPEC-ENC-01 (Debian 13 image, hardware AV1)

Status: **code and image definition done; image NOT built and hardware NOT verified.**
The environment this was done in has no container runtime (no docker/podman/buildah),
no reachable GPU (`/dev/dri/renderD128` cannot be opened), and running the Python test
suite was not permitted. Everything below marked *measured* was actually run; everything
else is stated as unverified.

## 1. Base image

| Stage | Before | After |
|---|---|---|
| frontend-builder | `node:24-bookworm-slim` | `node:24-trixie-slim` (**tag not verified**: Docker Hub was unreachable; if it does not exist, revert this one line to bookworm, since the stage does not ship in the runtime image and cannot affect `av1_vaapi`) |
| backend-builder | `python:3.11-slim-bookworm` | `python:3.11-slim-trixie` (tag verified by the spec author, not by me) |
| runtime | `python:3.11-slim-bookworm` | `python:3.11-slim-trixie` |

Python stays 3.11 (`pyproject.toml`: `>=3.11,<3.14`); the `python:` images ship their own
interpreter, so trixie's system Python version is irrelevant to the app.

## 2. Package re-resolution

There were **no pinned APT packages** in the Dockerfile (the spec assumed some). Every
runtime package was resolved against the trixie index with `apt-cache policy` on a
Debian 13 host (*measured*). All exist in trixie main, so none were dropped:

ffmpeg 7:7.1.5-0+deb13u1 · libsndfile1 1.2.2 · util-linux 2.41.5 · eject 2.41.5 ·
ca-certificates 20250419 · curl 8.14.1 · gosu 1.17 · build-essential 12.12 · pkg-config 1.8.1 ·
libc6-dev 2.41 · libssl-dev 3.5.9 · libexpat1-dev 2.9.0 · libavcodec-dev 7:7.1.5 ·
zlib1g-dev 1.3.1 · **added:** libva2 2.22.0 · libva-drm2 2.22.0 · intel-media-va-driver
25.2.3 · vainfo 2.22.0.

- **MakeMKV** is not an APT package and is not in the image. It is compiled on first
  start against `libavcodec-dev`, which moves from ffmpeg 5.1 to 7.1 (libavcodec 61).
  **Not verified** that the current makemkv-oss compiles against it. Check the first
  container start log for `MakeMKV ... installed` before relying on ripping.
- **Driver risk (important).** Debian's description of the main-component
  `intel-media-va-driver` 25.2.3 lists its encoders as "JPEG, AVC, HEVC and VP9". **AV1 is
  not mentioned**, and it is not established that 25.2.3 recognises a Wildcat Lake GPU at
  all. The Dockerfile therefore takes `--build-arg INTEL_MEDIA_DRIVER=intel-media-va-driver-non-free`
  (it enables the non-free component for that build). The entrypoint's vainfo line (below)
  tells which case applies on basilius.
- Why the bookworm image had no `iHD_drv_video.so`: `--no-install-recommends` installs
  libva without any driver. The driver is now named explicitly.

## 3. CRF to VAAPI quality mapping

`av1_vaapi` has no `-crf`. `-global_quality` is the AV1 `base_q_idx` (0–255) in **CQP** but
an ICQ quality factor in **ICQ**, and `-rc_mode auto` lets the driver choose. So the mode
is pinned: `-rc_mode CQP`, and the I/B factors are passed explicitly (they are ffmpeg's
defaults today): IDR = 0.8·q, P = q, B = 1.25·q + 1.25.

*Measured* (ffmpeg 7.1.5 / SVT-AV1 2.3.0, 720×480 synthetic, `-crf 22 -preset 6`, frame
headers read with `-bsf:v trace_headers`): of 96 frames, **48 (the top non-reference
layer) are at q_idx 88 = 4·CRF**. Every reference frame is finer: key frame 20, middle
layers 23–81, mean about 77.

So 4·CRF is SVT's *coarsest* quantizer. Using it as the CQP value would put every VAAPI P
frame at SVT's worst level, and every B frame worse (111). The mapping instead pins
VAAPI's coarsest frame (B) to SVT's coarsest:

    q = floor((4·CRF − 1.25) / 1.25)      CRF 22 → 69 (I 55, P 69, B 88)
                                          CRF 24 → 75, CRF 27 → 85

`floor` rather than `round` guarantees B ≤ 4·CRF for every CRF (round gives CRF 23 → B 93).
SVT's `-preset` is a speed lever with no VAAPI equivalent and is not mapped.

**Known gaps (why the hardware path is OFF by default, see section 6):** the VAAPI key frame
is coarser (55 vs 20), and CQP has no adaptive quantization (SVT's AQ / variance boost).
The mapping was derived from SVT's behaviour, not checked against `av1_vaapi` output. That
check needs the GPU.

## 4. Probe / fallback logic (`encode_hook.py`)

Order per encode, in `transcode_file`:
1. The CPU arguments are selected exactly as before (`_select_video_args`, including its
   probes), so they are known-good before any hardware attempt.
2. `_hardware_video_args(plan)` returns av1_vaapi args only if **all** of these hold:
   `ENGRAM_ENCODE_HWACCEL` ≠ 0; the plan is an AV1 classifier plan; not HDR (av1_vaapi has no
   option to write mastering metadata); **no film-grain synthesis** (a *required* SVT param
   the hardware cannot do); `av1_vaapi` is in `ffmpeg -encoders`; the render node exists;
   and the existing `_encoder_accepts` probe passes (normal mode, then `-low_power 1`, which
   recent Intel needs for AV1; 640×480 probe input). The verdicts are cached per process.
   An interrupted probe is not cached and falls back.
3. One log line per encode: `Encoding hook: encoder=av1_vaapi (hardware)` or
   `Encoding hook: encoder=libsvtav1 (fallback: <reason>)`, or for HEVC plans
   `encoder=libx265 (<reason>)`.
4. If the hardware encode fails, it is re-run once with the CPU args under the same slot
   (not after a 24 h timeout). Only the final failure is recorded on the panel.

Untouched: `_legacy_video_args`; the kill switch never reaches the hardware code (it asks
nothing of ffmpeg). Staging/publish paths, the DB, the matcher and the hook's ordering are
not touched.

Which classes are eligible today: `interlaced` (all resolutions), `animation`, and
`live_action_clean` at all resolutions (SPEC-048 dropped its film-grain=4 synthesis to 0 after
the principal judged the hardware encode visually equivalent, 2026-12-01). **HDR and any plan
that requires film-grain > 0 always stay on libsvtav1**, as do the fixed command and HEVC.

## 5. Container wiring

- `docker/entrypoint.sh` step 5: `gosu <name>` rebuilds supplementary groups from
  `/etc/group`, so compose `group_add` GIDs were silently dropped at the privilege drop,
  and only `/dev/sr0` was granted. Now every supplementary GID the entrypoint holds is
  re-granted, plus the owning group of every `/dev/sr*`, `/dev/dri/renderD*` and `/dev/dri/card*`.
- Step 5b: a non-fatal `vainfo` check as the runtime user at start. It logs whether
  `VAProfileAV1Profile0` has an encode entrypoint.
- Build-time `RUN` check: `av1_vaapi` listed, `iHD_drv_video.so` present with all libraries
  resolved, `vainfo` present. No device exists during `docker build`, so this is as far
  as a build-time check can go.
- The repo's `docker-compose.yml` has **no** `group_add` and no `/dev/dri` mount; the spec's
  description must be of the deployment compose on basilius, which is not in this repo.

## 6. Deviation: `ENGRAM_ENCODE_HWACCEL` defaults to 0, not 1

The spec asks for default `1`, but hard constraint 1 says not to alter quality silently. With
an uncalibrated mapping (section 3) and no GPU to check it on, default-on would change
encode quality the moment the image deploys. It is one env var to turn on after the
calibration in section 8.

## 7. Verification results

| # | Required | Result |
|---|---|---|
| 1 | `ffmpeg -encoders` in the built image | **Not run in an image** (no container runtime). *Measured on a Debian 13 host with the same ffmpeg 7.1.5-0+deb13u1 build:* `V....D av1_vaapi AV1 (VAAPI) (codec av1)`, and `av1_qsv` is listed. |
| 2 | `vainfo` on renderD128 | **Not run.** No GPU. `ffmpeg -init_hw_device vaapi=va:/dev/dri/renderD128` here: `No VA display found for device /dev/dri/renderD128. Device creation failed: -22.` (exit 234). |
| 3 | Real av1_vaapi encode | **Not run.** No GPU. |
| 4 | libsvtav1 fallback works | *Measured* with the exact commands the hook builds, on ffmpeg 7.1.5, using a 20 s MPEG-2 720×480 interlaced + AC-3 source. Legacy/kill-switch command → `codec_name=av1 … pix_fmt=yuv420p`, audio `ac3` kept, 5 259 504 B. Interlaced-class CPU command (bwdif, CRF 24, film-grain=0) → `codec_name=av1`, `ac3` kept, 6 136 361 B. Not run through Python (see #5). |
| 5 | Test suite ≥ HEAD | **Not run** (pytest/ruff execution was refused in this session). Static count of test functions: 260 at HEAD in the 9 encode/classifier files, 275 now (+15 in `test_encode_hook_hwaccel.py`; nothing removed). `py_compile` passes on all edited files. |

CPU timing reference (*measured*, this host, not basilius): the legacy command took 27.06 s
wall for 600 frames (0.74× realtime). **No av1_vaapi comparison is possible here.**

## 8. To do on basilius before setting ENGRAM_ENCODE_HWACCEL=1

```sh
docker build -t engram:enc01-trixie .            # local tag; not pushed
docker run --rm --device /dev/dri engram:enc01-trixie \
  sh -c "ffmpeg -hide_banner -encoders | grep -E 'av1_vaapi|av1_qsv'; \
         vainfo --display drm --device /dev/dri/renderD128 | head -20"
# If no VAProfileAV1Profile0 encode entrypoint, rebuild with
#   --build-arg INTEL_MEDIA_DRIVER=intel-media-va-driver-non-free
# Then on one real DVD title, compare quality and size, and time both encoders:
#   libsvtav1 -crf 24 -preset 6 (interlaced class)  vs  the av1_vaapi args the hook logs
#   ffmpeg -i ref.mkv -i out.mkv -lavfi "[0:v]bwdif=mode=send_frame:parity=auto:deint=all[r];[1:v][r]ssim" -f null -
```
Run the test suite (`uv run pytest tests/unit/test_encode_hook_hwaccel.py tests/unit/test_codec_classifier.py …`)
before deploying.
