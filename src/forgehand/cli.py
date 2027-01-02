"""CLI: forgehand [--game DIR] [--forge REL] [--data-dir DIR] COMMAND

Commands:
  setup                               first run: install the
                                      ForgeHand program folder and
                                      the package's dxgi.dll into
                                      the game folder, and record
                                      the setup next to the program.
                                      With no --game, the
                                      game folder is looked for
                                      (the Epic launcher's install
                                      records, Ubisoft Connect's
                                      registry entry) and the one
                                      folder found is confirmed
                                      before it is used
  unsetup                             undo the install wiring:
                                      remove ForgeHand's dxgi.dll
                                      (hash checked) and any 1.x
                                      shortcut wiring still present,
                                      and remove the recorded setup;
                                      the forges are left as they are
  uninstall                           remove ForgeHand in one
                                      command: put the vanilla
                                      forges back first, then undo
                                      the setup (dxgi.dll and the
                                      recorded setup removed, and
                                      ForgeHand's own state files
                                      with them). Stops before
                                      undoing anything when a
                                      forge cannot be put back
  sync [--mods DIR]                   sync the game with the mods
                                      folder and exit; never
                                      launches anything. This is
                                      the command the dxgi.dll in
                                      the game folder runs at each
                                      game launch: exit 0 means the
                                      game may start, exit 3 means
                                      another sync is already
                                      running so this one stood
                                      down and the game may still
                                      start, and any other failure
                                      exit means it must not.
                                      Without --forge, every forge
                                      in the game folder is synced
                                      and each payload goes to the
                                      one forge that holds its
                                      entry; with --forge, only
                                      that one forge is synced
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
                                      folder, then launch the game.
                                      Kept for command line use;
                                      after setup, the dxgi.dll in
                                      the game folder runs the sync
                                      at every launch on its own.

--game can be left out once setup has recorded the game folder;
an explicit --game always wins over the recorded one. The same
goes for --forge and --data-dir.

Exit codes: 0 ok, 1 failure, 2 usage error. The sync
command also has exit 3: another sync is already running,
so that sync stood down and the game may start.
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
        if result.already_running:
            # The shared sync result has one meaning in both
            # commands: another sync is already running, so
            # this one stands down with exit 3, the same as
            # cmd_sync. Launch adds only that the game was
            # not launched from this invocation; the sync
            # already running will finish the work.
            print("another ForgeHand sync is already "
                  "running, so this launch is standing down")
            print("the sync already running will finish "
                  "the work")
            print("the game was not launched")
            return 3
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


def cmd_sync(args, handler) -> int:
    """Sync only, and report through the exit code.

    This is the command the dxgi.dll in the game folder runs
    at each game launch: the same multi-forge sync the launch
    command performs, with nothing launched afterwards. Exit
    0 means the sync succeeded (a rebuild, a restore, or
    nothing to do) and the game may start. Exit 3 means
    another ForgeHand sync is already in progress (the run
    lock is held by a live run), so this sync stood down and
    the game may still start: the sync already running will
    finish the work. Any other failure exit means the game
    must not start, and the reason is in the log. The sync
    logic itself is the handler's, shared with launch; this
    command only wires the arguments and the exit code.
    """
    mods_dir = args.mods or str(handler.data_dir / "Mods")
    result = handler.sync(mods_dir)
    if not result.ok:
        if result.already_running:
            print("another ForgeHand sync is already "
                  "running, so this sync is standing down")
            print("the sync already running will finish "
                  "the work")
            return 3
        print(f"sync failed: {result.message}")
        print("the reason is in the log")
        return 1
    print(result.message)
    for c in result.conflicts:
        print(f"conflict: entry {c.entry_number} ({c.entry_name}), "
              f"resource {c.file_id}: {', '.join(c.contenders)} "
              f"changed it; {c.winner} won (later in load order)")
    for r in result.refused:
        print(f"skipped: {r.name}: {r.reason}")
    return 0


def cmd_status(args, handler) -> int:
    for line in handler.status():
        print(line)
    return 0


def _ask_yes(prompt) -> bool:
    """Ask a yes or no question on the console. Enter alone
    means yes; only an explicit no (n or no, in any case)
    declines. An answer that cannot be read at all (the
    input is closed) counts as no: setup installs files into
    the game folder, and that should never happen on an answer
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
    restore command runs), then undo the setup, then remove
    ForgeHand's own state files and the program folder it
    installed in the game folder.

    The order is the safety. If a forge cannot be put back
    (it matches neither the recorded original nor the build
    ForgeHand put in place: the game update or repair case),
    the restore reports failure and the uninstall stops
    there, with the DLL and the setup left exactly as they
    are, so the install is never half removed while a forge
    sits in a state ForgeHand cannot account for. When
    nothing was ever applied, the restore has nothing to do
    and the undo goes ahead.

    The state files are ForgeHand's own (journals, backups,
    the log, the cleanup record); the user's payload files
    in the data folder's Mods folder are never deleted. The
    installed program folder in the game folder is removed
    too, unless the running program itself lives in it: then
    it is left, and the closing message says it can be
    deleted by hand.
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
              "DLL and the setup were left as they are; "
              "sort out the problem above and run uninstall "
              "again.")
        return 1
    print(f"forges put back: {result.message}")
    print("removing the install ...")
    removed = firstrun.remove_setup(firstrun.program_dir(),
                                    firstrun.desktop_dir())
    if not removed.ok:
        print(f"uninstall failed: {removed.message}")
        return 1
    print(removed.message)
    try:
        kept = firstrun.read_config(firstrun.program_dir())
    except firstrun.SetupError:
        kept = None
    if kept is not None:
        # remove_setup kept the record because the DLL in the
        # game folder could not be verified as ForgeHand's
        # and was left in place. The uninstall is not done:
        # wiping the state files now would take the cleanup
        # record (the other copy of the DLL hash) with them
        # and strand that DLL for good.
        print("ForgeHand is not fully uninstalled: the "
              "dxgi.dll in the game folder was left in place, "
              "so the setup record was kept and the rest of "
              "the removal was not done. Deal with that file, "
              "then run uninstall again.")
        return 1
    for note in firstrun.remove_install_state(game, data_dir):
        print(note)
    if firstrun.remove_game_program_folder(
            game, firstrun.program_dir()):
        print("the forgehand folder ForgeHand installed in "
              "the game folder was removed")
        print("ForgeHand is uninstalled.")
    else:
        print("ForgeHand is uninstalled. The folder this "
              "program lives in can be deleted by hand; "
              "nothing in it is needed any more.")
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
                        f"{DEFAULT_FORGE}; for launch, sync and "
                        "restore, leaving it out covers every forge "
                        "in the game folder")
    p.add_argument("--data-dir", default=None,
                   help="where backups, the journal and the log live "
                        "(default: a ForgeHandData folder in the "
                        "game folder)")
    sub = p.add_subparsers(dest="command", required=True)
    su = sub.add_parser("setup", help="first run: install the "
                                      "program folder and dxgi.dll "
                                      "into the game folder and "
                                      "record the setup")
    su.set_defaults(func=cmd_setup)
    un = sub.add_parser("unsetup", help="undo the install wiring: "
                                        "remove ForgeHand's dxgi.dll "
                                        "and the recorded setup; "
                                        "the forges are left as "
                                        "they are")
    un.set_defaults(func=cmd_unsetup)
    ui = sub.add_parser("uninstall", help="remove ForgeHand: put "
                                          "the vanilla forges "
                                          "back, then undo the "
                                          "setup")
    ui.set_defaults(func=cmd_uninstall)
    sy = sub.add_parser("sync", help="sync the mods folder with "
                                     "the game forges and exit; "
                                     "never launches anything (this "
                                     "is what dxgi.dll runs at "
                                     "each game launch)")
    sy.add_argument("--mods", default=None,
                    help="folder holding the mod payloads (default: "
                         "a Mods folder inside the data folder)")
    sy.set_defaults(func=cmd_sync)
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
        print("ForgeHand's dxgi.dll is in the game folder: "
              "launch the game the way you always do and "
              "ForgeHand syncs your mods first.")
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
    # launch and sync sync every forge unless --forge was
    # passed, and restore puts every forge back unless
    # --forge was passed.
    if args.game is None or args.data_dir is None or \
            (args.command not in ("launch", "restore", "sync")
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
            if args.command not in ("launch", "restore", "sync") and \
                    args.forge is None:
                args.forge = config.get("forge")
    if args.game is None:
        print("forgehand: the game folder is needed: pass "
              "--game DIR, or run setup first")
        return 2
    if args.command in ("launch", "restore", "sync") and \
            args.forge is None:
        syncer = MultiForgeSync(args.game, args.data_dir)
        return args.func(args, syncer)
    handler = Handler(args.game, args.forge or DEFAULT_FORGE,
                      args.data_dir)
    return args.func(args, handler)


if __name__ == "__main__":
    sys.exit(main())
