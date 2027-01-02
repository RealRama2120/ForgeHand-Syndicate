"""CLI: forgeprobe inspect <file.forge> [--json]

Exit codes: 0 ok, 1 probe failure, 2 usage error.
Read-only: this tool cannot modify the file it inspects.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from . import __version__
from .probe import ProbeError, probe


def cmd_inspect(args) -> int:
    try:
        r = probe(args.file)
    except ProbeError as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 1
    if args.json:
        print(json.dumps({"ok": True, **r.to_dict()}, indent=2))
    else:
        print(f"file:   {r.path}")
        print(f"size:   {r.size} bytes")
        print(f"sha256: {r.sha256}")
        print(f"header (first bytes, hex): {r.header_hex[:191]}...")
        print(f"header (ascii): {r.header_ascii}")
        print("format claim: NONE - generic facts only, .forge internals not parsed")
    return 0


def cmd_list(args) -> int:
    from .forge import Forge, ForgeError
    try:
        fg = Forge.open(args.file)
    except ForgeError as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 1
    print(f"forge version: {fg.version}")
    print(f"entries: {len(fg.entries)}")
    for e in fg.entries:
        print(f"{e.number}\t{e.file_id}\t{e.size}\t{e.name}")
    return 0


def cmd_verify(args) -> int:
    from collections import Counter
    from .forge import Forge, ForgeError
    try:
        fg = Forge.open(args.file)
    except ForgeError as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 1
    counts = Counter()
    broken = []
    try:
        for e in fg.entries:
            state = fg.verify_entry(e)
            counts[state] += 1
            if state == "broken":
                broken.append(e.number)
    except ForgeError as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 1
    print(f"entries: {len(fg.entries)}")
    for state, n in sorted(counts.items()):
        print(f"{state}: {n}")
    if broken:
        print(f"broken entries: {broken}")
        return 1
    return 0


_UNSAFE_NAME_CHARS = set('<>:"/\\|?*')


def _entry_name_is_safe(name) -> bool:
    """Whether a file name built from an entry name can be
    written as a plain file name on Windows, the strictest of
    the common filesystems.

    Entry names come out of the file being read, so they are
    not trusted: a name holding a path separator would write
    outside the output folder on any system, and a name
    holding a colon would silently write a Windows alternate
    data stream instead of the file, while the other forbidden
    characters (< > " | ? *) fail outright there. All of those
    names work fine on Linux, so extract refuses them instead
    of writing something other than the file it reported.
    """
    if not name:
        return False
    return not any(c in _UNSAFE_NAME_CHARS or ord(c) < 32
                   for c in name)


def cmd_extract(args) -> int:
    from pathlib import Path
    from .forge import Forge, ForgeError
    try:
        fg = Forge.open(args.file)
    except ForgeError as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 1
    if not args.all and not 0 <= args.entry < len(fg.entries):
        print(json.dumps(
            {"ok": False,
             "error": f"entry {args.entry} is out of range: the file "
                      f"has {len(fg.entries)} entries"}))
        return 2
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    targets = fg.entries if args.all else [fg.entries[args.entry]]
    try:
        for e in targets:
            data = fg.extract_entry(e)
            name = f"{e.number}_-_{e.name}.data" if e.name \
                else f"{e.number}.data"
            if not _entry_name_is_safe(name):
                print(json.dumps(
                    {"ok": False,
                     "error": f"entry {e.number} has a name that cannot "
                              f"be used as a file name: {e.name!r}"}))
                return 1
            # Write to a temp file in the same folder and
            # rename it over the target, so a run stopped
            # mid-write leaves the previous file (or no file)
            # in place, never a partial one under the final
            # name.
            target = out_dir / name
            tmp = out_dir / (name + ".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, target)
            print(f"{e.number}\t{len(data)}\t{name}")
    except ForgeError as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 1
    return 0


def cmd_rebuild(args) -> int:
    from .forge import Forge, ForgeError
    try:
        fg = Forge.open(args.file)
        fg.rebuild(args.out)
    except ForgeError as e:
        print(json.dumps({"ok": False, "error": str(e)}))
        return 1
    print(f"rebuilt: {args.out}")
    return 0


def build_parser():
    p = argparse.ArgumentParser(prog="forgeprobe",
        description="Syndicate .forge container tool (read, verify, extract, rebuild)")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="command", required=True)
    i = sub.add_parser("inspect", help="inspect a .forge file read-only")
    i.add_argument("file")
    i.add_argument("--json", action="store_true")
    i.set_defaults(func=cmd_inspect)
    li = sub.add_parser("list", help="list the entries of a .forge file")
    li.add_argument("file")
    li.set_defaults(func=cmd_list)
    v = sub.add_parser("verify", help="verify every entry's block checksums")
    v.add_argument("file")
    v.set_defaults(func=cmd_verify)
    x = sub.add_parser("extract", help="extract decompressed .data entries")
    x.add_argument("file")
    x.add_argument("out")
    x.add_argument("--entry", type=int, default=0)
    x.add_argument("--all", action="store_true")
    x.set_defaults(func=cmd_extract)
    r = sub.add_parser("rebuild", help="rebuild a .forge from its parsed layout")
    r.add_argument("file")
    r.add_argument("out")
    r.set_defaults(func=cmd_rebuild)
    return p


def _utf8_streams() -> None:
    """Point the console streams at UTF-8 before anything is
    printed. On Windows the console code page cannot represent
    every character a file path can contain, and printing one
    would otherwise kill the run with a UnicodeEncodeError. A
    stream that cannot be reconfigured (a captured stream in
    a test, for example) is skipped and left as it is."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8",
                               errors="replace")
        except (AttributeError, ValueError, OSError):
            continue


def main(argv=None) -> int:
    _utf8_streams()
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
