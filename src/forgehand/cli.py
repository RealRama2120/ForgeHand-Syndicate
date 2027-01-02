"""CLI: forgehand [--game DIR] [--forge REL] [--data-dir DIR] COMMAND

Commands:
  setup                               first run: record the game
                                      folder next to the program,
                                      put the launcher file in the
                                      game folder, and point the
                                      game's own desktop shortcut
                                      at it. With no --game, the
                                      game folder is looked for
                                      (the Epic launcher's install
                                      records, Ubisoft Connect's
                                      registry entry) and the one
                                      folder found is confirmed
                                      before it is used
  unsetup                             put the game's shortcut back
                                      the way it was and remove
                                      the launcher and the
                                      recorded setup; nothing else
  uninstall                           remove ForgeHand in one
                                      command: put the vanilla
                                      forges back first, then undo
                                      the setup (the shortcut back
                                      the way it was, the launcher
                                      and the recorded setup
                                      removed). Stops before
                                      undoing anything when a
                                      forge cannot be put back
  apply --mod PATH [--mod PATH ...]   build the merged forge from the
                                      vanilla original and put it in
                                      place (each PATH is a .data
                                      payload or a folder of them;
                                      argument order is load order)
  restore                             put the vanilla forges back:
                                      every forge ForgeHand has a
                                      build in place for; with
                                      --forge, only that one forge
  status                              say what state things are in
  launch [--mods DIR] [--no-launch]   sync the game with the mods
                                      folder, then launch the game
                                      (this is the launch trigger:
                                      after setup, the game's own
                                      shortcut runs it for you).
                                      Without --forge,
                                      every forge in the game folder
                                      is synced and each payload goes
                                      to the one forge that holds
                                      its entry; with --forge, only
                                      that one forge is synced.

--game can be left out once setup has recorded the game folder;
an explicit --game always wins over the recorded one. The same
goes for --forge and --data-dir.

Exit codes: 0 ok, 1 failure, 2 usage error.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import __version__, firstrun
from .handler import DEFAULT_FORGE, Handler
from .multiforge import MultiForgeSync


def cmd_apply(args, handler) -> int:
    result = handler.apply(args.mod)
    if not result.ok:
        print(f"apply failed: {result.message}")
        return 1
    print(result.message)
    for c in result.conflicts:
        print(f"conflict: entry {c.entry_number} ({c.entry_name}), "
              f"resource {c.file_id}: {', '.join(c.contenders)} "
              f"changed it; {c.winner} won (later in load order)")
    return 0


def cmd_restore(args, handler) -> int:
    result = handler.restore()
    if not result.ok:
        print(f"restore failed: {result.message}")
        return 1
    print(result.message)
    return 0


DEFAULT_LAUNCH = "uplay://launch/1875/0"


def cmd_launch(args, handler) -> int:
    mods_dir = args.mods or str(handler.data_dir / "Mods")
    result = handler.sync(mods_dir)
    if not result.ok:
        print(f"launch stopped: {result.message}")
        print("the game was not launched; the reason is in the log")
        return 1
    print(result.message)
    for c in result.conflicts:
        print(f"conflict: entry {c.entry_number} ({c.entry_name}), "
              f"resource {c.file_id}: {', '.join(c.contenders)} "
              f"changed it; {c.winner} won (later in load order)")
    for r in result.refused:
        print(f"skipped: {r.name}: {r.reason}")
    if args.no_launch:
        print("the game was not launched (--no-launch)")
        return 0
    if hasattr(os, "startfile"):
        # startfile is Windows only, and it raises when the
        # target cannot be opened (the program or protocol
        # handler for it is not installed, for example). The
        # sync has already succeeded at this point, so that is
        # reported in plain words, not as a crash.
        try:
            os.startfile(args.launch_target)
        except OSError:
            print(f"start the game yourself ({args.launch_target}); "
                  "ForgeHand has already done its work, but Windows "
                  "could not open the launch target")
            return 0
        print(f"launched: {args.launch_target}")
    else:
        print(f"start the game yourself ({args.launch_target}); "
              "ForgeHand has already done its work")
    return 0


def cmd_status(args, handler) -> int:
    for line in handler.status():
        print(line)
    return 0


def _ask_yes(prompt) -> bool:
    """Ask a yes or no question on the console. Enter alone
    means yes; only an explicit no (n or no, in any case)
    declines. An answer that cannot be read at all (the
    input is closed) counts as no: setup rewires the game's
    shortcut, and that should never happen on an answer
    nobody gave."""
    try:
        answer = input(prompt)
    except EOFError:
        return False
    return answer.strip().lower() not in ("n", "no")


def cmd_setup(args) -> int:
    if not args.game:
        found = firstrun.detect_game_folders()
        if not found:
            print("setup could not find the game folder: no "
                  "Syndicate install turned up in the Epic "
                  "launcher's install records or in Ubisoft "
                  "Connect's registry entry. Name the folder "
                  "yourself: forgehand --game DIR setup")
            return 1
        if len(found) > 1:
            print("setup found more than one folder that "
                  "looks like a Syndicate install:")
            for folder in found:
                print(f"  {folder}")
            print("name the one you mean: forgehand --game "
                  "DIR setup")
            return 1
        print(f"found the game here: {found[0]}")
        if not _ask_yes("Use this game folder? [Y/n] "):
            print("setup stopped and nothing was changed. "
                  "To use a different folder: forgehand "
                  "--game DIR setup")
            return 1
        args.game = str(found[0])
    result = firstrun.setup_first_run(
        args.game, args.forge or DEFAULT_FORGE, args.data_dir,
        firstrun.program_dir(), firstrun.desktop_dir())
    if not result.ok:
        print(f"setup failed: {result.message}")
        return 1
    print(result.message)
    return 0


def cmd_unsetup(args) -> int:
    result = firstrun.remove_setup(firstrun.program_dir(),
                                   firstrun.desktop_dir())
    if not result.ok:
        print(f"unsetup failed: {result.message}")
        return 1
    print(result.message)
    return 0


def cmd_uninstall(args) -> int:
    """Remove ForgeHand in one command: put the vanilla
    forges back first (the same hash checked restore the
    restore command runs), then undo the setup.

    The order is the safety. If a forge cannot be put back
    (it matches neither the recorded original nor the build
    ForgeHand put in place: the game update or repair case),
    the restore reports failure and the uninstall stops
    there, with the shortcut and the setup left exactly as
    they are, so the install is never half removed while a
    forge sits in a state ForgeHand cannot account for.
    When nothing was ever applied, the restore has nothing
    to do and the undo goes ahead.
    """
    try:
        config = firstrun.read_config(firstrun.program_dir())
    except firstrun.SetupError as e:
        print(f"uninstall failed: {e}")
        return 1
    if config is None:
        print("ForgeHand is not set up on this computer, so "
              "there is nothing to uninstall.")
        return 1
    game = args.game or config.get("game_dir")
    data_dir = args.data_dir or config.get("data_dir")
    print(f"putting the game's forges back ({game}) ...")
    result = MultiForgeSync(game, data_dir).restore()
    if not result.ok:
        print(f"uninstall stopped: {result.message}. The "
              "shortcut and the setup were left as they are; "
              "sort out the problem above and run uninstall "
              "again.")
        return 1
    print(f"forges put back: {result.message}")
    print("putting the shortcut back and removing the "
          "setup ...")
    removed = firstrun.remove_setup(firstrun.program_dir(),
                                    firstrun.desktop_dir())
    if not removed.ok:
        print(f"uninstall failed: {removed.message}")
        return 1
    print(removed.message)
    print("ForgeHand is uninstalled. The ForgeHandData "
          "folder in the game folder and the folder this "
          "program lives in can be deleted by hand; nothing "
          "in them is needed any more.")
    return 0


def build_parser():
    p = argparse.ArgumentParser(
        prog="forgehand",
        description="ForgeHand handler for Assassin's Creed Syndicate")
    p.add_argument("--version", action="version",
                   version=f"%(prog)s {__version__}")
    p.add_argument("--game", default=None,
                   help="the Syndicate game folder (can be left "
                        "out once setup has recorded it)")
    p.add_argument("--forge", default=None,
                   help="forge file inside the game folder; for "
                        "apply and status it defaults to "
                        f"{DEFAULT_FORGE}; for launch and restore, "
                        "leaving it out covers every forge in the "
                        "game folder")
    p.add_argument("--data-dir", default=None,
                   help="where backups, the journal and the log live "
                        "(default: a ForgeHandData folder in the "
                        "game folder)")
    sub = p.add_subparsers(dest="command", required=True)
    su = sub.add_parser("setup", help="first run: record the game "
                                      "folder and point the game's "
                                      "own shortcut at ForgeHand")
    su.set_defaults(func=cmd_setup)
    un = sub.add_parser("unsetup", help="put the game's shortcut "
                                        "back and remove the "
                                        "recorded setup")
    un.set_defaults(func=cmd_unsetup)
    ui = sub.add_parser("uninstall", help="remove ForgeHand: put "
                                          "the vanilla forges "
                                          "back, then undo the "
                                          "setup")
    ui.set_defaults(func=cmd_uninstall)
    a = sub.add_parser("apply", help="apply mods and rebuild the forge")
    a.add_argument("--mod", action="append", required=True,
                   help="a .data payload or a folder of payloads; "
                        "repeat for load order")
    a.set_defaults(func=cmd_apply)
    r = sub.add_parser("restore", help="put the vanilla forges "
                                       "back (every forge, unless "
                                       "--forge names one)")
    r.set_defaults(func=cmd_restore)
    s = sub.add_parser("status", help="report the current state")
    s.set_defaults(func=cmd_status)
    l = sub.add_parser("launch", help="sync the mods folder, then "
                                      "launch the game")
    l.add_argument("--mods", default=None,
                   help="folder holding the mod payloads (default: "
                        "a Mods folder inside the data folder)")
    l.add_argument("--launch-target", default=DEFAULT_LAUNCH,
                   help="what to open after syncing (default: "
                        + DEFAULT_LAUNCH + ")")
    l.add_argument("--no-launch", action="store_true",
                   help="sync only; do not launch the game")
    l.set_defaults(func=cmd_launch)
    return p


def _frozen_setup() -> None:
    """When running as a frozen standalone program, point the LZO
    helper lookup at the copy bundled with the executable."""
    if not getattr(sys, "frozen", False):
        return
    if os.environ.get("FORGE_LZO999"):
        return
    for folder in (Path(sys.executable).parent,
                   Path(getattr(sys, "_MEIPASS", ""))):
        helper = folder / "lzo999.exe"
        if helper.exists():
            os.environ["FORGE_LZO999"] = str(helper)
            return


def _utf8_streams() -> None:
    """Point the console streams at UTF-8 before anything is
    printed. The frozen program runs in a plain Windows
    console, whose code page cannot represent every character
    a game path or a mod name can contain; printing one would
    otherwise kill the run with a UnicodeEncodeError. A stream
    that cannot be reconfigured (a captured stream in a test,
    for example) is skipped and left as it is."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8",
                               errors="replace")
        except (AttributeError, ValueError, OSError):
            continue


def _wait_for_enter() -> None:
    """Wait for Enter before the window closes. Only the
    no-arguments run does this: that is the double-click
    case, where the console window would otherwise close
    before the result can be read. An input that is already
    closed is fine and does not hold anything up."""
    try:
        input("Press Enter to close this window.")
    except EOFError:
        pass


def _no_arguments() -> int:
    """Running with no arguments at all: the double-click
    case. With a setup recorded, say which game folder is
    set up and how to remove ForgeHand. With none, run the
    setup flow, which finds the game folder and asks before
    using it. Either way, wait for Enter at the end so the
    window stays open long enough to read what happened."""
    try:
        config = firstrun.read_config(firstrun.program_dir())
    except firstrun.SetupError as e:
        print(f"forgehand: {e}")
        _wait_for_enter()
        return 1
    if config is not None:
        print("ForgeHand is set up for the game folder "
              f"{config.get('game_dir')}.")
        print("Launch the game through its desktop shortcut "
              "and ForgeHand syncs your mods first.")
        print("To remove ForgeHand: forgehand uninstall")
        _wait_for_enter()
        return 0
    args = build_parser().parse_args(["setup"])
    code = cmd_setup(args)
    _wait_for_enter()
    return code


def main(argv=None) -> int:
    _utf8_streams()
    _frozen_setup()
    if argv is None:
        argv = sys.argv[1:]
    if not argv:
        return _no_arguments()
    args = build_parser().parse_args(argv)
    if args.command in ("setup", "unsetup", "uninstall"):
        return args.func(args)
    # Fill in what the command line left out from the setup
    # record, when there is one. Explicit flags always win. The
    # recorded forge fills in the single-forge commands only:
    # launch syncs every forge unless --forge was passed, and
    # restore puts every forge back unless --forge was passed.
    if args.game is None or args.data_dir is None or \
            (args.command not in ("launch", "restore")
             and args.forge is None):
        try:
            config = firstrun.read_config(firstrun.program_dir())
        except firstrun.SetupError as e:
            if args.game is None:
                # The game folder itself has to come from the
                # record here, so a record that cannot be read
                # leaves the command nowhere to go.
                print(f"forgehand: {e}")
                return 1
            # The command line already names the game folder.
            # The record was only going to fill in the fields
            # still missing, and each of those has a default
            # (the data folder inside the game folder, every
            # forge for launch and restore, the default forge
            # otherwise), so a record that cannot be read does
            # not block a command that does not need it. A
            # restore named with --game alone is the plain
            # case: it never needed the record at all.
            config = None
        if config is not None:
            if args.game is None:
                args.game = config.get("game_dir")
            if args.data_dir is None:
                args.data_dir = config.get("data_dir")
            if args.command not in ("launch", "restore") and \
                    args.forge is None:
                args.forge = config.get("forge")
    if args.game is None:
        print("forgehand: the game folder is needed: pass "
              "--game DIR, or run setup first")
        return 2
    if args.command in ("launch", "restore") and \
            args.forge is None:
        syncer = MultiForgeSync(args.game, args.data_dir)
        return args.func(args, syncer)
    handler = Handler(args.game, args.forge or DEFAULT_FORGE,
                      args.data_dir)
    return args.func(args, handler)


if __name__ == "__main__":
    sys.exit(main())
