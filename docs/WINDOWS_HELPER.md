# Building the compressor helper for Windows

## What the helper is

`forge.py` compresses with LZO1X-999, the compressor the game's own
toolchain used, because it reproduces the stock block bytes. The
Python route into that function crashes, so compression goes
through a small C program, `tools/lzo999.c`, which reads blocks on
stdin and writes compressed blocks on stdout.

Without the helper, `forge.py` falls back to LZO1X-1. The output is
still valid and the game accepts it, but entries come out larger
than stock. The helper is a size and fidelity improvement, not a
hard requirement.

## The automated build

This repo's GitHub Action (the windows-build workflow) builds
`lzo999.exe` on a Windows runner with MSYS2 and offers it as a
build artifact, and runs the full test suite on Windows with the
helper in place.

## Building it by hand on Windows

1. Install MSYS2, from https://www.msys2.org. Open the MSYS2
   UCRT64 shell (the one whose prompt says UCRT64, not the plain
   MSYS shell).
2. Install the compiler and the LZO library, once:

       pacman -S mingw-w64-ucrt-x86_64-gcc mingw-w64-ucrt-x86_64-lzo2

3. Run the build from this repo:

       ./tools/build-lzo999-windows.sh tools/lzo999.c lzo999.exe

   The script compiles with `-static`, so the exe does not need
   MSYS2 DLLs at run time.
4. Put `lzo999.exe` where the handler finds it: either in the
   ForgeHandData folder inside the game folder (the handler
   checks there on start), or anywhere else with the
   `FORGE_LZO999` environment variable set to its full path.

## The other half: decompression on Windows

Decompression does not use the helper. `forge.py` loads the LZO
shared library through ctypes and tries, in order, the Linux names
(`liblzo2.so.2`, `liblzo2.so`), the Windows names
(`liblzo2-2.dll`, `lzo2.dll`, `liblzo2.dll`), and the macOS name
(`liblzo2.dylib`), then the system library search. A Windows
install therefore still needs an LZO 2 DLL reachable on the library
path (the MSYS2 package above provides `liblzo2-2.dll`). This is
part of the Windows packaging work and is noted here so it is not
discovered by surprise.

## Long paths on Windows

Windows holds paths to the classic 260 character limit unless
both the program and the machine opt in to long paths. The frozen
program carries the program half: the build workflow passes
`tools/forgehand.manifest` to PyInstaller, and that manifest
declares `longPathAware`. The machine half is the
`LongPathsEnabled` policy (the registry value of that name under
`HKLM\SYSTEM\CurrentControlSet\Control\FileSystem`, or the
matching group policy), available on Windows 10 version 1607 and
later. With both halves in place the program can work in game
folders whose full paths run past the old limit; with the policy
off, long paths still fail the way they always have.
