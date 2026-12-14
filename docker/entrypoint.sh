#!/usr/bin/env bash
#
# Engram container entrypoint. Runs as root to set up state, install/register
# MakeMKV, and grant optical-drive access, then drops to an unprivileged user
# (PUID/PGID) via gosu before launching the server.
set -euo pipefail

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
INSTALL_DIR="${MAKEMKV_INSTALL_DIR:-/config/makemkv}"
SETTINGS="/config/.MakeMKV/settings.conf"

# 1. Persistent state directories (all under /config because HOME=/config).
mkdir -p /config/.engram /config/.MakeMKV /config/.cache/huggingface "${INSTALL_DIR}"

# 2. Create the runtime user/group at the requested PUID/PGID.
if ! getent group "${PGID}" >/dev/null 2>&1; then
    groupadd -g "${PGID}" engram
fi
if ! getent passwd "${PUID}" >/dev/null 2>&1; then
    useradd -u "${PUID}" -g "${PGID}" -d /config -s /usr/sbin/nologin engram
fi
USER_NAME="$(getent passwd "${PUID}" | cut -d: -f1)"

# 3. First-run MakeMKV compile (skips if already built for this version).
#    MAKEMKV_SKIP_INSTALL lets CI / smoke tests boot without the slow compile.
if [ -z "${MAKEMKV_SKIP_INSTALL:-}" ]; then
    if [ ! -x "${INSTALL_DIR}/bin/makemkvcon" ]; then
        if ! /usr/local/bin/install-makemkv.sh; then
            echo "WARNING: MakeMKV install failed — ripping is unavailable until resolved." >&2
        fi
    fi
fi

# Make makemkvcon discoverable on PATH and its libraries loadable.
if [ -x "${INSTALL_DIR}/bin/makemkvcon" ]; then
    ln -sf "${INSTALL_DIR}/bin/makemkvcon" /usr/local/bin/makemkvcon
    echo "${INSTALL_DIR}/lib" > /etc/ld.so.conf.d/makemkv.conf
    ldconfig
fi

# 4. Seed the MakeMKV license from MAKEMKV_APP_KEY (merge, don't clobber).
if [ -n "${MAKEMKV_APP_KEY:-}" ]; then
    touch "${SETTINGS}"
    # Rebuild the file with the new app_Key first, then the other lines. Using
    # printf '%s' (not sed) keeps the key value out of any regex/replacement
    # context, so a key with characters special to sed can't corrupt the file.
    {
        printf 'app_Key = "%s"\n' "${MAKEMKV_APP_KEY}"
        grep -vE '^[[:space:]]*app_Key[[:space:]]*=' "${SETTINGS}" || true
    } > "${SETTINGS}.tmp"
    mv "${SETTINGS}.tmp" "${SETTINGS}"
    # The server runs as PUID and (re)writes this file on startup, so it must own it.
    chown "${PUID}:${PGID}" "${SETTINGS}"
fi

# 5. Device access.  `gosu <name>` rebuilds the supplementary groups from
#    /etc/group, so any GID the container was started with (compose
#    `group_add`) is DROPPED at the privilege drop unless the runtime user is a
#    member of it in /etc/group.  So: (a) re-grant every supplementary GID the
#    entrypoint itself holds (that is what `group_add` gave it), and (b) grant
#    the owning group of each optical drive and each GPU render node, whatever
#    their host GIDs are.  This used to cover /dev/sr0 only.
grant_gid() {
    local gid="$1" fallback_name="$2" group
    [ -n "${gid}" ] && [ "${gid}" != "0" ] || return 0
    if ! getent group "${gid}" >/dev/null 2>&1; then
        # The name is cosmetic; suffix the GID so two unknown GIDs never collide.
        groupadd -g "${gid}" "${fallback_name}-${gid}"
    fi
    group="$(getent group "${gid}" | cut -d: -f1)"
    usermod -aG "${group}" "${USER_NAME}"
}
for gid in $(id -G); do
    grant_gid "${gid}" "hostgrp"
done
for dev in /dev/sr[0-9]* /dev/dri/renderD[0-9]* /dev/dri/card[0-9]*; do
    [ -e "${dev}" ] || continue
    case "${dev}" in
        /dev/sr*) name=optical ;;
        *) name=render ;;
    esac
    grant_gid "$(stat -c '%g' "${dev}")" "${name}"
done

# 5b. VA-API smoke check, logged and never fatal: a broken GPU stack shows up at
#     container start instead of at the first encode.  The encode hook still
#     probes for itself and falls back to libsvtav1.
VAAPI_DEVICE="${ENGRAM_ENCODE_VAAPI_DEVICE:-/dev/dri/renderD128}"
if [ -e "${VAAPI_DEVICE}" ]; then
    if VAINFO_OUT="$(gosu "${USER_NAME}" vainfo --display drm --device "${VAAPI_DEVICE}" 2>&1)"; then
        # Here-strings, not `echo | grep -q`: under pipefail an early-exiting
        # grep -q can SIGPIPE the echo and turn a match into a failure.
        grep -m1 -E 'Driver version' <<<"${VAINFO_OUT}" >&2 || true
        if grep -qE 'VAProfileAV1Profile0[[:space:]]*:[[:space:]]*VAEntrypointEncSlice' \
            <<<"${VAINFO_OUT}"; then
            echo "VA-API: AV1 hardware encode available on ${VAAPI_DEVICE}." >&2
        else
            echo "VA-API: ${VAAPI_DEVICE} has no AV1 encode entrypoint; AV1 encodes use libsvtav1." >&2
        fi
    else
        echo "VA-API: vainfo failed on ${VAAPI_DEVICE}; AV1 encodes use libsvtav1:" >&2
        tail -n 3 <<<"${VAINFO_OUT}" >&2
    fi
fi

# 6. Own the persistent state as the runtime user. A recursive chown over the
#    whole volume (whisper models, caches) is slow, so only run it when the
#    PUID/PGID change — tracked by a stamp file. Files the app creates later are
#    already owned correctly because it runs as this user.
OWNERSHIP_STAMP="/config/.ownership-${PUID}-${PGID}"
if [ ! -f "${OWNERSHIP_STAMP}" ]; then
    chown -R "${PUID}:${PGID}" /config
    touch "${OWNERSHIP_STAMP}"
fi

# 6b. Engram source volumes (SPEC-051). The image holds dependencies only; the
#     backend tree is mounted at /app and the frontend tree at /frontend. A
#     missing mount must fail loudly, never start a broken server.
APP_DIR="/app"
FRONTEND_DIR="/frontend"
if [ ! -f "${APP_DIR}/app/main.py" ]; then
    echo "ERROR: ${APP_DIR}/app/main.py not found. Mount the Engram backend source" >&2
    echo "       volume at ${APP_DIR} (compose: - ./backend:/app). The image does not" >&2
    echo "       contain Engram's source." >&2
    exit 1
fi
if [ ! -f "${FRONTEND_DIR}/package.json" ]; then
    echo "ERROR: ${FRONTEND_DIR}/package.json not found. Mount the Engram frontend" >&2
    echo "       source volume at ${FRONTEND_DIR} (compose: - ./frontend:/frontend)." >&2
    exit 1
fi

# 6c. Build the SPA from the mounted frontend source and install it where
#     main.py serves it from (<main.py dir>/static). The build runs in a scratch
#     copy so nothing (dist/, a node_modules link, root-owned files) is written
#     into the host's frontend checkout. node_modules is always the one baked
#     into the image from the lockfile (a host node_modules may be stale or
#     built for another OS/arch). vite.config.ts reads the version from
#     ../backend/app/__init__.py, so the scratch tree links backend -> /app.
#     npm's cache/logs go to the scratch dir, not root-owned into /config.
SPA_WORK="$(mktemp -d /tmp/engram-spa.XXXXXX)"
mkdir -p "${SPA_WORK}/frontend"
tar -C "${FRONTEND_DIR}" --exclude=./node_modules --exclude=./dist -cf - . \
    | tar -C "${SPA_WORK}/frontend" -xf -
ln -s /opt/frontend/node_modules "${SPA_WORK}/frontend/node_modules"
ln -s "${APP_DIR}" "${SPA_WORK}/backend"
echo "Building the web UI from ${FRONTEND_DIR} ..." >&2
(
    cd "${SPA_WORK}/frontend"
    npm_config_cache="${SPA_WORK}/.npm" npm_config_update_notifier=false npm run build
)
rm -rf "${APP_DIR}/app/static"
mkdir -p "${APP_DIR}/app/static"
cp -a "${SPA_WORK}/frontend/dist/." "${APP_DIR}/app/static/"
chown -R "${PUID}:${PGID}" "${APP_DIR}/app/static"
rm -rf "${SPA_WORK}"

# Run the server from the mounted backend source.
cd "${APP_DIR}"

# 7. Drop privileges (gosu by name applies the user's supplementary groups,
#    including the optical group joined above) and exec the server.
exec gosu "${USER_NAME}" "$@"
