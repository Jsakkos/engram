#!/usr/bin/env bash
#
# check_linux_bundle_glibc.sh - fail when a Linux PyInstaller bundle would not
# load on the oldest glibc we support.
#
# Usage:
#   backend/scripts/check_linux_bundle_glibc.sh <bundle-dir> [max-glibc]
#
# max-glibc defaults to $ENGRAM_MAX_GLIBC, else 2.39 (Ubuntu 24.04 LTS).
#
# Why: the dynamic loader always takes libc.so.6 from the HOST, so everything
# else in the bundle has to be satisfiable by the host's glibc. v0.45.x was
# built after ubuntu-latest silently moved to 26.04 (glibc 2.43) and shipped a
# bundled libmvec.so.1 (a glibc component PyInstaller does not exclude) that
# demanded GLIBC_ABI_DT_X86_64_PLT. On Ubuntu 24.04 every faster-whisper import
# failed, ASR never ran, and every TV disc fell to review. Nothing in CI noticed,
# because the build host could of course load its own libraries.
#
# Three checks, each of which would have caught it:
#   1. the build host's glibc is not newer than max-glibc (runner image drift);
#   2. no glibc library (libc, libm, libmvec, ld-linux, ...) is in the bundle;
#   3. no bundled ELF file needs a GLIBC_x.y symbol version newer than
#      max-glibc, or a GLIBC_ABI_* marker the baseline does not define.
#      Markers carry no number, so the ones the baseline glibc provides are
#      listed in BASELINE_ABI_MARKERS (GLIBC_ABI_DT_RELR exists since 2.36).
#
# Exit codes: 0 pass, 1 incompatible bundle or host, 2 usage error.

set -uo pipefail

BUNDLE="${1:-}"
MAX="${2:-${ENGRAM_MAX_GLIBC:-2.39}}"
if [ -z "$BUNDLE" ]; then
  echo "usage: $0 <bundle-dir> [max-glibc]" >&2
  exit 2
fi
if [ ! -d "$BUNDLE" ]; then
  echo "bundle directory not found: $BUNDLE" >&2
  exit 2
fi
if ! command -v objdump > /dev/null; then
  echo "objdump not found (install binutils)" >&2
  exit 2
fi

# version_gt A B: true when A is strictly newer than B (dotted versions).
version_gt() {
  [ "$1" != "$2" ] && [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | tail -n1)" = "$1" ]
}

# Unnumbered GLIBC_ABI_* markers the 2.39 baseline defines. Anything else (e.g.
# GLIBC_ABI_DT_X86_64_PLT, the marker that broke v0.45.x) only exists on a newer
# glibc. Override with ENGRAM_BASELINE_ABI_MARKERS when raising the baseline.
BASELINE_ABI_MARKERS="${ENGRAM_BASELINE_ABI_MARKERS:-GLIBC_ABI_DT_RELR}"

fail=0

# 1. Build host glibc.
host=$(getconf GNU_LIBC_VERSION 2> /dev/null | awk '{print $2}')
echo "build host glibc: ${host:-unknown}, max supported: $MAX"
if [ -n "$host" ] && version_gt "$host" "$MAX"; then
  echo "::error::build host glibc $host is newer than the supported baseline $MAX." \
    "Pin the runner (e.g. ubuntu-24.04) instead of ubuntu-latest."
  fail=1
fi

# 2. glibc's own libraries must never be bundled. Keep in step with the
#    _GLIBC_SONAME filter in backend/engram.spec.
glibc_re='^(ld-linux[[:alnum:]_-]*|libc|libm|libmvec|libpthread|libdl|librt|libutil|libresolv|libnsl|libanl|libBrokenLocale|libthread_db|libnss_[[:alnum:]_]+|libc_malloc_debug|libmemusage|libpcprofile|libSegFault)\.so(\.[0-9.]+)?$'
bundled=$(find "$BUNDLE" \( -type f -o -type l \) -printf '%f\n' | grep -E "$glibc_re" | sort -u)
if [ -n "$bundled" ]; then
  echo "::error::glibc libraries are bundled (they must come from the host):"
  printf '%s\n' "$bundled" | sed 's/^/  /'
  fail=1
fi

# 3. Symbol-version requirements of every bundled ELF file.
elf_count=0
newest="0"
offenders=""
while IFS= read -r -d '' f; do
  magic=$(head -c 4 "$f" 2> /dev/null | od -An -tx1 | tr -d ' \n')
  [ "$magic" = "7f454c46" ] || continue
  elf_count=$((elf_count + 1))
  needs=$(objdump -p "$f" 2> /dev/null | grep -oE 'GLIBC_(ABI_[A-Z0-9_]+|[0-9]+(\.[0-9]+)+)' | sort -u)
  [ -n "$needs" ] || continue
  for v in $needs; do
    case "$v" in
      GLIBC_ABI_*)
        case " $BASELINE_ABI_MARKERS " in
          *" $v "*) ;;
          *) offenders+="  ${f#"$BUNDLE"/}: needs $v"$'\n' ;;
        esac
        ;;
      *)
        num="${v#GLIBC_}"
        version_gt "$num" "$newest" && newest="$num"
        if version_gt "$num" "$MAX"; then
          offenders+="  ${f#"$BUNDLE"/}: needs $v"$'\n'
        fi
        ;;
    esac
  done
done < <(find "$BUNDLE" -type f -print0)

echo "scanned $elf_count ELF files; newest GLIBC symbol version required: $newest"
if [ "$elf_count" -eq 0 ]; then
  echo "::error::no ELF files found under $BUNDLE; is this a Linux bundle?"
  fail=1
fi
if [ -n "$offenders" ]; then
  echo "::error::bundled files need a glibc newer than $MAX:"
  printf '%s' "$offenders"
  fail=1
fi

if [ "$fail" -eq 0 ]; then
  echo "glibc compatibility check passed (loads on glibc >= $newest)"
fi
exit "$fail"
