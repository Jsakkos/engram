# SPEC-049 — make the multi-arch image build work on arm64

## Goal

`Release Container Image (GHCR)` for `v0.45.2-fork.9` (run 46763585020) built and smoke-tested
fine on amd64, then FAILED in the `Push image` step, which rebuilds for
`linux/amd64,linux/arm64`. The arm64 runtime layer fails with:

```
E: Unable to locate package libigdgmm12
```

`libigdgmm12` is an x86-only Intel package; it does not exist in Debian trixie's arm64
repositories. Two later blocks are also amd64-only: the pinned `_amd64.deb` iHD driver and
its `/usr/lib/x86_64-linux-gnu/dri/iHD_drv_video.so` path checks.

Make the runtime stage build on BOTH architectures while leaving the amd64 image functionally
identical. This is a build fix only — no encoder behaviour changes.

## Evidence

- CI run: https://github.com/mliradelc/engram/actions/runs/46763585020
- Failing step: `Push image` (`docker buildx build ... --platform linux/amd64,linux/arm64 ... --push`)
- Smoke build (single arch, `load: true`) passed; version smoke and MakeMKV detection passed.
- GHCR tag list has no `0.45.2-fork.9` (highest published: `0.45.2-fork.8`).
- Dockerfile currently installs `libigdgmm12` unconditionally at line 76, extracts the
  amd64-only iHD `.deb` at lines 97-104, and checks the x86_64 driver path at lines 111-117.

## Files that may change

1. `Dockerfile` — runtime stage only (built-in `ARG TARGETARCH` guards).
2. `SPEC-049-multiarch-vaapi-build.md` — this spec (new file, commit it).

Anything else needs an amendment first. Do NOT edit application Python, tests, the workflow,
compose files, `.env`, or any historical SPEC.

## Required behaviour

- Declare `ARG TARGETARCH` in the runtime stage (Docker's built-in arch arg; the file already
  uses `# syntax=docker/dockerfile:1`).
- The common apt package set stays exactly as-is for both arches, EXCEPT `libigdgmm12`, which
  must be installed only when `TARGETARCH = amd64`. Use a shell conditional inside the existing
  RUN (minimal diff), not a new stage.
- The pinned iHD `.deb` install/extract block (URL + SHA512 unchanged) must run only on amd64.
  On arm64 it must be skipped with a clear `echo`, not fail.
- The build-time VAAPI smoke check must keep `ffmpeg -encoders | grep av1_vaapi` and
  `command -v vainfo` on BOTH arches (both are arch-independent), but the
  `/usr/lib/x86_64-linux-gnu/dri/iHD_drv_video.so` existence and `ldd` checks must run only on
  amd64.
- Keep `ARG INTEL_MEDIA_DRIVER` as-is even though it appears unused — that is a separate
  cleanup, out of scope here.
- Keep the amd64 image byte-for-byte equivalent in intent: same packages, same pinned driver
  SHA512, same smoke checks. Only the guards are new.

## Why this is correct

The deployment target (CT111 on basilius) is amd64 Wildcat Lake, so only amd64 needs the iHD
driver and `libigdgmm12`. arm64 has no Intel Media fixed-function hardware; a multi-arch
image that builds arm64 with the CPU encoder path is the right shape. The runtime hook already
gates hardware on `os.path.exists(device)` and `ffmpeg -encoders`, so an arm64 host without the
driver simply falls back to `libsvtav1` — no application change needed.

## Verification (all must be quoted with real output)

1. `cd backend && uv sync --frozen && uv run pytest tests/unit/ -q` — quote the exact summary
   line; no new failures. (No Docker is available on this host, so do NOT attempt a local
   build — CI is the authoritative multi-arch check.)
2. `git diff -- Dockerfile` — confirm only the intended guards were added.
3. Confirm the SHA512 string `2539462eee...` and the `.deb` URL are unchanged from HEAD.

## Commit rule

Commit the Dockerfile and this spec TOGETHER in one commit on the current branch
(`enc-01/trixie-vaapi`) using the repo's configured noreply identity
(`8040628+mliradelc@users.noreply.github.com`). Do NOT move, push, delete or re-tag anything;
do NOT deploy or touch CT111. Report the commit hash, the exact test summary line, and any
claim in this spec you found to be wrong about the code.
