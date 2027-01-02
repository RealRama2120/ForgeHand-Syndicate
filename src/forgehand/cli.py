"""CLI: forgehand [--game DIR] [--forge REL] [--data-dir DIR] COMMAND

Commands:
  uninstall                           remove ForgeHand in one
                                      command: put the vanilla
                                      forges back first, then undo
                                      the install (dxgi.dll and
                                      the install record removed,
                                      and ForgeHand's own state
                                      files with them). Stops
                                      before undoing anything when
                                      a forge cannot be put back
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
Installing ForgeHand is putting the package's dxgi.dll and
the forgehand folder into the game folder. There is no
install command: on the first launch the dxgi.dll runs the
sync, and the handler, finding no install record yet,
readies itself from its own location inside the game folder
before the sync runs (see firstrun.bootstrap_install).

--game can be left out once ForgeHand has recorded the game
folder; an explicit --game always wins over the recorded one.
The same goes for --forge and --data-dir.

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
from .handler import (DEFAULT_FORGE, Handler, RunLock,
                      RunLockHeldError, default_data_dir)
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


def cmd_sync(args, handler) -> int:
    """Sync only, and report through the exit code.

    This is the command the dxgi.dll in the game folder runs
    at each game launch: the multi-forge sync, with nothing
    launched afterwards. Exit
    0 means the sync succeeded (a rebuild, a restore, or
    nothing to do) and the game may start. Exit 3 means
    another ForgeHand sync is already in progress (the run
    lock is held by a live run), so this sync stood down and
    the game may still start: the sync already running will
    finish the work. Any other failure exit means the game
    must not start, and the reason is in the log. The sync
    logic itself is the handler's; this command only wires
    the arguments and the exit code.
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


def cmd_uninstall(args) -> int:
    """Remove ForgeHand in one command: put the vanilla
    forges back first (the same hash checked restore the
    restore command runs), then undo the install, then remove
    ForgeHand's own state files and the program folder it
    installed in the game folder.

    The order is the safety. If a forge cannot be put back
    (it matches neither the recorded original nor the build
    ForgeHand put in place: the game update or repair case),
    the restore reports failure and the uninstall stops
    there, with the DLL and the install record left exactly
    as they are, so the install is never half removed while a forge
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
        print("ForgeHand is not installed on this computer, "
              "so there is nothing to uninstall.")
        return 1
    game = args.game or config.get("game_dir")
    data_dir = args.data_dir or config.get("data_dir")
    print(f"putting the game's forges back ({game}) ...")
    result = MultiForgeSync(game, data_dir).restore()
    if not result.ok:
        print(f"uninstall stopped: {result.message}. The "
              "DLL and the install record were left as they "
              "are; sort out the problem above and run "
              "uninstall again.")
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
              "so the install record was kept and the rest of "
              "the removal was not done. Deal with that file, "
              "then run uninstall again.")
        return 1
    try:
        for note in firstrun.remove_install_state(game,
                                                  data_dir):
            print(note)
        program_folder_removed = \
            firstrun.remove_game_program_folder(
                game, firstrun.program_dir())
    except Exception as e:
        # A file Windows will not let go of (read only, or
        # held open) must end the uninstall as a plain words
        # failure the user can act on and retry, never as a
        # traceback partway through the removal.
        print("uninstall failed: ForgeHand's own files could "
              f"not all be removed ({e}). Close the game and "
              "anything using the game folder, then run "
              "uninstall again.")
        return 1
    if program_folder_removed:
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
                        "out once ForgeHand has recorded it)")
    p.add_argument("--forge", default=None,
                   help="forge file inside the game folder; for "
                        "apply and status it defaults to "
                        f"{DEFAULT_FORGE}; for sync and "
                        "restore, leaving it out covers every forge "
                        "in the game folder")
    p.add_argument("--data-dir", default=None,
                   help="where backups, the journal and the log live "
                        "(default: a ForgeHandData folder in the "
                        "game folder)")
    sub = p.add_subparsers(dest="command", required=True)
    ui = sub.add_parser("uninstall", help="remove ForgeHand: put "
                                          "the vanilla forges "
                                          "back, then undo the "
                                          "install")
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
    case. With an install record, say which game folder
    ForgeHand is installed for and how to remove it. With
    none, say in plain words how to install: put the files
    in the game folder and launch the game, and ForgeHand
    readies itself on that first launch. Either way, wait
    for Enter at the end so the window stays open long enough
    to read what happened."""
    try:
        config = firstrun.read_config(firstrun.program_dir())
    except firstrun.SetupError as e:
        print(f"forgehand: {e}")
        _wait_for_enter()
        return 1
    if config is not None:
        print("ForgeHand is installed for the game folder "
              f"{config.get('game_dir')}.")
        print("ForgeHand's dxgi.dll is in the game folder: "
              "launch the game the way you always do and "
              "ForgeHand syncs your mods first.")
        print("To remove ForgeHand: forgehand uninstall")
        _wait_for_enter()
        return 0
    print("ForgeHand is not installed yet. To install it, "
          "put the dxgi.dll and the forgehand folder from "
          "the ForgeHand release into the game folder (the "
          "folder that holds the game itself), then launch "
          "the game: ForgeHand readies itself on the first "
          "launch, and from then on it syncs your mods each "
          "time the game starts.")
    _wait_for_enter()
    return 0


def _log_failure(game_dir, data_dir, message) -> None:
    """Write a failure message to the handler log, best
    effort.

    On the DLL path the handler runs windowless, so a message
    that is only printed reaches nobody, and the DLL's stop
    message points at the log in ForgeHandData. A failure
    that happens before any Handler exists (a refused
    bootstrap, a refused restamp) is written through the
    handler's log writer for the resolved game folder,
    creating ForgeHandData if needed. A logging failure must
    never mask the original failure, so every error here is
    swallowed.
    """
    try:
        Handler(game_dir, DEFAULT_FORGE, data_dir).log(message)
    except Exception:
        pass


def _heal_cleanup_install_fields(args) -> None:
    """After a successful sync, restore the cleanup record's
    install fields from the config when they are missing.

    This is the repair for a run that died between the
    bootstrap's config write and its cleanup record write,
    and for a damaged record the handler rebuilt from the
    journals without them: the bootstrap never runs again
    while a config exists, so without this the install half
    of the record would stay missing for good. The firstrun
    writer carries the record's forge list through exactly.
    Best effort: a healing failure does not change the
    sync's own result.
    """
    try:
        config = firstrun.read_config(firstrun.program_dir())
    except firstrun.SetupError:
        return
    if config is None:
        return
    try:
        firstrun.ensure_cleanup_install_fields(
            args.game, args.data_dir, config)
    except Exception:
        pass


def _record_needs_bootstrap() -> bool:
    """Whether the install record next to the program still
    needs the first launch bootstrap: there is no record at
    all, or the record is a legacy 1.x one (version 1 or 2).
    A 1.x install wrote its record into the installed program
    folder in the game folder too, and a 2.0.0 deploy by copy
    over that folder leaves the old record sitting there; the
    mere presence of a record must not strand that install
    unmigrated, so a legacy record bootstraps (and migrates)
    on the first sync, while a version 3 record means the
    bootstrap already ran. A damaged record does not
    bootstrap: the command reports the damage, as it always
    has, rather than writing over damage it cannot read."""
    try:
        config = firstrun.read_config(firstrun.program_dir())
    except firstrun.SetupError:
        return False
    if config is None:
        return True
    return config.get("version") in \
        firstrun.LEGACY_CONFIG_VERSIONS


def main(argv=None) -> int:
    _utf8_streams()
    _frozen_setup()
    if argv is None:
        argv = sys.argv[1:]
    if not argv:
        return _no_arguments()
    args = build_parser().parse_args(argv)
    if args.command == "uninstall":
        return args.func(args)
    # When the install record next to the program is missing
    # or a legacy 1.x one, the game folder can still be named
    # by the program's own
    # location: the folder the program sits in, when the
    # program folder is the forgehand folder inside a folder
    # that looks like a Syndicate install. This derivation is
    # read only; it writes nothing and creates no record.
    if args.game is None and _record_needs_bootstrap():
        program_folder = firstrun.program_dir()
        if program_folder.name.casefold() == \
                firstrun.PROGRAM_FOLDER_NAME and \
                firstrun._looks_like_syndicate(
                    program_folder.parent):
            args.game = str(program_folder.parent)
    # First launch bootstrap, on the sync path only: when the
    # record is missing or a legacy 1.x one and the program
    # is in place
    # in the resolved game folder (the resolved folder is the
    # program folder's parent), record the install before the
    # sync runs. This is the route the dxgi.dll takes at the
    # first game launch: it runs the sync, and the sync can
    # only work once the record exists. A failed bootstrap
    # fails the sync with its message. Status, apply, and
    # restore never bootstrap and write no record: a report
    # and a removal side flow do not ready an install. When
    # --game names a folder the program is not in place in,
    # no bootstrap runs either; the sync proceeds or fails
    # exactly as a hand run does.
    if args.command == "sync" and \
            _record_needs_bootstrap() and \
            args.game is not None and \
            firstrun._program_in_place(
                firstrun.program_dir(), args.game):
        # The bootstrap runs before the sync's own run lock
        # exists, so two launches racing the first launch
        # could run it twice at once over the same fixed temp
        # file names, and one racer could fail on a replace or
        # an unlink the other had already done. The bootstrap
        # is therefore guarded by the data folder's run lock
        # itself: a racer that finds a fresh lock already held
        # stands down with exit 3, the same stand down a sync
        # gives, because the winning run's bootstrap covers
        # this install and its sync will finish the work. The
        # guard is released before the sync is dispatched, so
        # the sync takes the lock in the usual way.
        guard_dir = (Path(args.data_dir) if args.data_dir
                     else default_data_dir(args.game))
        guard = RunLock(guard_dir)
        try:
            guard.acquire()
        except RunLockHeldError:
            print("another ForgeHand sync is already "
                  "running, so this sync is standing down")
            print("the sync already running will finish "
                  "the work")
            return 3
        try:
            result = firstrun.bootstrap_install(
                args.game, args.forge or DEFAULT_FORGE,
                args.data_dir, firstrun.program_dir())
        finally:
            guard.release()
        if not result.ok:
            _log_failure(args.game, args.data_dir,
                         f"the first launch record could not "
                         f"be written: {result.message}")
            print(result.message)
            return 1
    # Moved game folder, on the sync path only: the whole
    # folder was moved, the DLL derived the new folder and
    # named it, a config exists so no bootstrap runs, and the
    # records still point at the old folder. Restamp them for
    # the new folder before anything is dispatched.
    if args.command == "sync" and args.game is not None:
        try:
            firstrun.restamp_for_moved_game(
                args.game, args.data_dir,
                firstrun.program_dir())
        except firstrun.SetupError as e:
            _log_failure(args.game, args.data_dir,
                         f"the records could not be restamped "
                         f"for the moved game folder: {e}")
            print(str(e))
            return 1
    # Fill in what the command line left out from the install
    # record, when there is one. Explicit flags always win. The
    # recorded forge fills in the single-forge commands only:
    # sync syncs every forge unless --forge was passed, and
    # restore puts every forge back unless --forge was
    # passed.
    if args.game is None or args.data_dir is None or \
            (args.command not in ("restore", "sync")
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
            # forge for restore, the default forge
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
            if args.command not in ("restore", "sync") and \
                    args.forge is None:
                args.forge = config.get("forge")
    if args.game is None:
        print("forgehand: the game folder is needed: pass "
              "--game DIR")
        return 2
    if args.command in ("restore", "sync") and \
            args.forge is None:
        syncer = MultiForgeSync(args.game, args.data_dir)
        rc = args.func(args, syncer)
        if args.command == "sync" and rc == 0:
            _heal_cleanup_install_fields(args)
        return rc
    handler = Handler(args.game, args.forge or DEFAULT_FORGE,
                      args.data_dir)
    rc = args.func(args, handler)
    if args.command == "sync" and rc == 0:
        _heal_cleanup_install_fields(args)
    return rc


if __name__ == "__main__":
    sys.exit(main())
