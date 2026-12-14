# syntax=docker/dockerfile:1

# Engram — Linux container image.
#
# DEPENDENCIES ONLY (SPEC-051). The image carries the OS, apt packages, the
# Python virtualenv (/opt/venv, from backend/pyproject.toml + uv.lock), Node 24
# and the frontend node_modules (/opt/frontend/node_modules, from
# frontend/package.json + package-lock.json), the entrypoint and the MakeMKV
# installer. It carries NO Engram source and NO compiled SPA: the backend tree
# is mounted at /app and the frontend tree at /frontend, and the entrypoint
# builds the SPA from /frontend at every start. A code edit therefore needs a
# container restart, never an image rebuild; the image only changes when a
# dependency input does.
#
# MakeMKV is intentionally NOT baked in — it is compiled into a persistent
# volume on first start (see docker/install-makemkv.sh) so this image never
# redistributes MakeMKV binaries.
#
# Debian 13 (trixie) throughout (SPEC-ENC-01): bookworm's ffmpeg 5.1 has no
# av1_vaapi encoder; trixie's 7.1 does.  See BUILD-NOTES-ENC-01.md.

# VA-API userspace driver.  Default: the main-component build the spec named.
# Debian describes that build's encoders as "JPEG, AVC, HEVC and VP9", so if
# vainfo on the target GPU shows no VAProfileAV1Profile0 encode entrypoint,
# rebuild with --build-arg INTEL_MEDIA_DRIVER=intel-media-va-driver-non-free
# (the non-free component is then enabled for that one package).
ARG INTEL_MEDIA_DRIVER=intel-media-va-driver

# ---------------------------------------------------------------------------
# Stage 1a: frontend dependencies (npm ci from the lockfile only)
# ---------------------------------------------------------------------------
FROM node:24-trixie-slim AS frontend-deps
WORKDIR /opt/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
# Output: /opt/frontend/node_modules (copied into the runtime image).

# ---------------------------------------------------------------------------
# Stage 1b: frontend compile gate. Runs `npm run build` against the source in
# the build context so a broken frontend still fails the image build, but its
# dist is NOT copied into the runtime image — only an empty marker file is, so
# that BuildKit cannot prune this stage as unreferenced.
# ---------------------------------------------------------------------------
FROM frontend-deps AS frontend-check
COPY frontend/ ./
# vite.config.ts reads the app version from ../backend/app/__init__.py.
COPY backend/app/__init__.py /opt/backend/app/__init__.py
RUN npm run build && rm -rf dist && touch /opt/frontend-build-checked

# ---------------------------------------------------------------------------
# Stage 2: Python dependency resolution (uv -> /opt/venv)
# ---------------------------------------------------------------------------
FROM python:3.11-slim-trixie AS backend-builder
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/
# The venv lives at /opt/venv, outside the /app source mount, so mounting the
# backend tree cannot hide it. Built at its final path because venv scripts
# carry absolute shebangs.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /build/backend
# The project itself is not installed (no [build-system]); it runs from the
# mounted source — mirrors CI's `uv sync --no-install-project`.
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --frozen --no-install-project --no-dev
# Output: /opt/venv

# ---------------------------------------------------------------------------
# Stage 3: runtime
# ---------------------------------------------------------------------------
FROM python:3.11-slim-trixie AS runtime
ARG INTEL_MEDIA_DRIVER
# BuildKit's built-in target arch (amd64 / arm64). The Intel iHD driver and
# libigdgmm12 exist only for amd64; arm64 builds skip them and the encode hook
# falls back to libsvtav1 there (SPEC-049).
ARG TARGETARCH

# Runtime tools + MakeMKV build toolchain (needed for the first-run compile) +
# gosu (privilege drop). The toolchain inflates the image but is the cost of
# keeping MakeMKV out of the published layers.
# VA-API: --no-install-recommends means ffmpeg pulls libva but NO driver (that
# is why the bookworm image had no iHD_drv_video.so), so libva and vainfo are
# named explicitly.
#
# iHD driver: Debian trixie ships only 25.2.3, whose init FAILS on the Wildcat
# Lake iGPU (va_openDriver() returns 1). Measured working: Ubuntu resolute's
# intel-media-va-driver-non-free 26.1.2+ds1-1 (va_openDriver() returns 0,
# VAProfileAV1Profile0 : VAEntrypointEncSlice present, real av1_vaapi encode
# produces a valid 1920x1080 av1 stream). Install ONLY its iHD_drv_video.so —
# do not add Ubuntu apt sources or replace Debian's userspace libva: the .so
# resolves cleanly against trixie's libva 2.22.0 with no missing libraries.
# Pinned by URL + SHA512 from `apt-get download --print-uris` on the CT100 host.
ARG IHD_DEB_URL=http://archive.ubuntu.com/ubuntu/pool/multiverse/i/intel-media-driver-non-free/intel-media-va-driver-non-free_26.1.2%2bds1-1_amd64.deb
ARG IHD_DEB_SHA512=2539462eee80c268f5faa6d1b4d062b8a28996878dfa41f97878fe67ab1be88baed6476799882eb95c8ad06fc84f6b10525f6b668faaff5e4938fde6f4d57175
# tesseract backs the on-disc subtitle fallback (SPEC-052). These are the same
# languages _TESSERACT_LANGS in app/matcher/embedded_subtitles.py maps (English
# comes with the base package): a stream in a language without data here is
# skipped with a warning, so adding an entry there means adding its package here.
RUN if [ "$TARGETARCH" = "amd64" ]; then arch_pkgs="libigdgmm12"; else arch_pkgs=""; fi \
    && apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        libva2 \
        libva-drm2 \
        $arch_pkgs \
        vainfo \
        dpkg-dev \
        libsndfile1 \
        util-linux \
        eject \
        ca-certificates \
        curl \
        gosu \
        build-essential \
        pkg-config \
        libc6-dev \
        libssl-dev \
        libexpat1-dev \
        libavcodec-dev \
        zlib1g-dev \
        tesseract-ocr \
        tesseract-ocr-spa \
        tesseract-ocr-deu \
        tesseract-ocr-fra \
        tesseract-ocr-ita \
        tesseract-ocr-jpn \
        tesseract-ocr-por \
        tesseract-ocr-nld \
    && rm -rf /var/lib/apt/lists/*

# Install the pinned Ubuntu iHD 26.1.2 driver (see rationale above). dpkg-deb
# extracts without registering a package, so Debian's apt state stays clean and
# no Ubuntu libraries leak into the image. SHA512 pins the exact binary.
# amd64 only: the pinned .deb is an _amd64 build.
RUN set -eu; \
    if [ "$TARGETARCH" != "amd64" ]; then \
        echo "Skipping Intel iHD driver install on $TARGETARCH (amd64-only)"; \
        exit 0; \
    fi; \
    curl -fsSL "$IHD_DEB_URL" -o /tmp/iHD.deb; \
    echo "$IHD_DEB_SHA512  /tmp/iHD.deb" | sha512sum -c -; \
    dpkg-deb -x /tmp/iHD.deb /tmp/iHDpkg; \
    drv=/usr/lib/x86_64-linux-gnu/dri/iHD_drv_video.so; \
    test -f /tmp/iHDpkg"$drv"; \
    install -m 0644 /tmp/iHDpkg"$drv" "$drv"; \
    rm -rf /tmp/iHD.deb /tmp/iHDpkg

# Build-time VA-API smoke check.  No GPU exists during `docker build`, so vainfo
# cannot enumerate a device here; what CAN break at build time is checked:
# ffmpeg exposes av1_vaapi, the iHD driver is installed and all of its shared
# libraries resolve, and vainfo is present.  The device-level check runs at
# container start (entrypoint step 5b) and in the hook's own probe.
# The iHD driver checks run on amd64 only (no driver is installed elsewhere).
RUN set -eu; \
    ffmpeg -hide_banner -encoders 2>/dev/null | grep -E '^ V\S* +av1_vaapi ' ; \
    if [ "$TARGETARCH" = "amd64" ]; then \
        drv=/usr/lib/x86_64-linux-gnu/dri/iHD_drv_video.so; \
        test -f "$drv"; \
        if ldd "$drv" | grep 'not found'; then echo "iHD driver has unresolved libraries" >&2; exit 1; fi; \
    else \
        echo "Skipping iHD driver checks on $TARGETARCH (amd64-only)"; \
    fi; \
    command -v vainfo; \
    ffmpeg -hide_banner -version | head -n1

# Python virtualenv (dependencies only; no Engram source).
COPY --from=backend-builder /opt/venv /opt/venv

# Node 24 + npm, so the entrypoint can build the SPA from the mounted frontend
# source. Taken from the same node:24-trixie-slim image the deps were installed
# with, so native modules in node_modules match this runtime (trixie, same arch).
COPY --from=frontend-deps /usr/local/bin/node /usr/local/bin/node
COPY --from=frontend-deps /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && node --version && npm --version

# Frontend dependencies, installed from the lockfile at build time so startup
# needs no network and no `npm ci`.
COPY --from=frontend-deps /opt/frontend/node_modules /opt/frontend/node_modules

# Engram source is NOT copied: mount the backend tree at /app and the frontend
# tree at /frontend (see docker-compose.yml). main.py serves the SPA from
# "<main.py dir>/static" = /app/app/static, which the entrypoint fills.
WORKDIR /app

# Entrypoint + MakeMKV installer.
COPY docker/entrypoint.sh docker/install-makemkv.sh /usr/local/bin/
RUN chmod +x /usr/local/bin/entrypoint.sh /usr/local/bin/install-makemkv.sh

ENV PATH="/opt/venv/bin:$PATH" \
    VIRTUAL_ENV=/opt/venv \
    HOME=/config \
    HF_HOME=/config/.cache/huggingface \
    DATABASE_URL="sqlite+aiosqlite:////config/.engram/engram.db" \
    HOST=0.0.0.0 \
    PORT=8000 \
    DEBUG=false \
    PUID=1000 \
    PGID=1000 \
    MAKEMKV_VERSION=latest

EXPOSE 8000
VOLUME ["/config"]

# Frontend compile-gate marker (last, so a frontend source change only
# invalidates this tiny layer).
COPY --from=frontend-check /opt/frontend-build-checked /opt/frontend/.build-checked

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
