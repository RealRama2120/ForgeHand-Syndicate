#!/usr/bin/env bash
# Build lzo999.exe, the Windows build of the LZO1X-999 helper.
#
# Run this inside the MSYS2 UCRT64 shell, not
# in a plain Windows command prompt and not in the MSYS shell.
# Needed first, once:
#
#   pacman -S mingw-w64-ucrt-x86_64-gcc mingw-w64-ucrt-x86_64-lzo2
#
# Usage:
#
#   ./build-lzo999-windows.sh [path to lzo999.c] [output name]
#
# Defaults: lzo999.c in the current folder, output lzo999.exe.
# The -static flag keeps the exe from needing MSYS2 DLLs at run
# time, so it can sit in the ForgeHand data folder on its own.
# Afterwards, either put lzo999.exe in the ForgeHand data folder
# or set the FORGE_LZO999 environment variable to its full path.

set -e

SRC="${1:-lzo999.c}"
OUT="${2:-lzo999.exe}"

if ! command -v gcc >/dev/null 2>&1; then
    echo "gcc not found. Run this in the MSYS2 UCRT64 shell after:" >&2
    echo "  pacman -S mingw-w64-ucrt-x86_64-gcc mingw-w64-ucrt-x86_64-lzo2" >&2
    exit 1
fi

if [ ! -f "$SRC" ]; then
    echo "source file not found: $SRC" >&2
    echo "pass the path to lzo999.c as the first argument" >&2
    exit 1
fi

gcc -O2 -static -o "$OUT" "$SRC" -llzo2
echo "built $OUT"
