#!/bin/sh
# Build the ForgeHand native host harness with the system
# C compiler and run it. The harness links the DLL's
# platform independent sources (fh_cleanup.c, fh_sha256.c,
# fh_path.c) with the POSIX host surface (fh_os_posix.c)
# under FH_HOST_TEST; it is a plain host build and does
# not need the mingw toolchain or Windows.
#
# Usage:
#   run_harness.sh              build and run every check
#   run_harness.sh parse FILE   build, then parse FILE with
#                               the real record parser and
#                               print the fields it read
#
# Exits nonzero when the build fails, when any harness
# check fails, or when parse mode cannot parse the file.
#
# When the mingw cross compiler is present, the script
# also builds the real DLL and checks that the built
# binary carries the "ForgeHand/dxgi-proxy" marker byte
# string the Python setup guard looks for. Without mingw
# that one check is skipped, with a line saying so.
set -e

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(CDPATH= cd -- "$HERE/../.." && pwd)
SRC="$ROOT/src/native"

CC=${CC:-}
if [ -z "$CC" ]; then
    for cand in cc clang gcc; do
        if command -v "$cand" >/dev/null 2>&1; then
            CC=$cand
            break
        fi
    done
fi
if [ -z "$CC" ]; then
    echo "run_harness: no C compiler found (looked for cc, clang, gcc)" >&2
    exit 127
fi

BUILD=$(mktemp -d)
trap 'rm -rf "$BUILD"' EXIT INT TERM

"$CC" -std=c99 -O1 -Wall -Wextra -DFH_HOST_TEST -I"$SRC" \
    "$HERE/fh_host_harness.c" \
    "$SRC/fh_cleanup.c" "$SRC/fh_sha256.c" "$SRC/fh_path.c" \
    "$SRC/fh_os_posix.c" \
    -o "$BUILD/fh_host_harness"

if [ "${1:-}" = "parse" ]; then
    exec "$BUILD/fh_host_harness" parse "$2"
fi

"$BUILD/fh_host_harness"

# The DLL marker check, only when the cross toolchain is
# here to build the real DLL with.
MINGW_CC=""
for cand in x86_64-w64-mingw32-clang x86_64-w64-mingw32-gcc; do
    if command -v "$cand" >/dev/null 2>&1; then
        MINGW_CC=$cand
        break
    fi
done
if [ -n "$MINGW_CC" ]; then
    "$MINGW_CC" -shared -Wall \
        "$SRC/dxgi_proxy.c" "$SRC/fh_cleanup.c" "$SRC/fh_sha256.c" \
        "$SRC/fh_path.c" "$SRC/fh_os_win.c" "$SRC/dxgi.def" \
        -o "$BUILD/dxgi.dll"
    if grep -a -q "ForgeHand/dxgi-proxy" "$BUILD/dxgi.dll"; then
        echo "marker: the built DLL carries ForgeHand/dxgi-proxy"
    else
        echo "marker: the built DLL does NOT carry ForgeHand/dxgi-proxy" >&2
        exit 1
    fi
else
    echo "marker: skipped (no mingw toolchain on this machine)"
fi
