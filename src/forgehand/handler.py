"""The ForgeHand handler: apply, restore and status for one forge.

Design rules, in the order they are enforced:

- The vanilla forge is backed up before anything changes, and the
  backup is pinned by SHA-256. The hash is recorded in the journal
  before the first swap and checked every time the backup is used.
- An apply always rebuilds from the vanilla backup, never from the
  file currently in the game folder, so re-running apply with a
  different mod set cannot stack changes.
- Mods merge at resource level through forgeprobe's merge code.
  When two mods change the same resource, the later mod in load
  order wins, and the clash is written to the log.
- The built forge is written out in full and checked before it goes
  anywhere near the game folder. The swap itself is a copy to a
  temporary file next to the game forge, then an atomic rename over
  it, so the game file is never half written.
- A journal in the data folder records the state. If a run stops in
  the middle of a swap, the next apply or restore notices, works out
  which complete file is in place, and settles the state before
  doing anything else.
- Once a forge is recorded, the game file has to hold bytes
  ForgeHand knows: the recorded vanilla forge, or the build
  ForgeHand put in place. Anything else means something outside
  ForgeHand changed the file (a game update or repair through the
  store client is the usual cause), and apply and restore refuse
  rather than write over it. The removal path in dxgi.dll works
  to the same rule.
- Runs take turns through a lock file in the data folder, so two
  ForgeHand runs cannot work on the same data folder at once.
- On any failure the game files are left exactly as they were (or
  put back to a known state by the recovery step) and the reason is
  written to the log in plain language.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from forgeprobe.container import ContainerError, DataContainer, merge_containers
from forgeprobe.forge import Forge, ForgeError

DEFAULT_FORGE = "dlc_14/DataPC_14_dlc.forge"
JOURNAL_NAME = "journal.json"
LOG_NAME = "forgehand.log"
CLEANUP_NAME = "cleanup.json"
# The cleanup record's format version. Version 1 was the
# 1.x record, which carried the shortcut wiring fields.
# Version 2 is the 2.0.0 record: it carries the install
# fields (program folder, the installed DLL and its hash)
# and no shortcut fields, and the forge entries are the
# same shape as version 1. The dxgi.dll checks this field
# before it trusts the record's shape, so any later shape
# change has to move the number.
CLEANUP_RECORD_VERSION = 2
# The default data folder inside the game folder. It is not
# called "ForgeHand": on the Vortex route the deployed program
# folder inside the game folder is named "forgehand", and on
# Windows the two names would be the same folder, so a Vortex
# removal would take the backups and the cleanup record away
# with the program and strand a built forge. "ForgeHandData"
# cannot collide with the program folder in any case.
DATA_DIR_NAME = "ForgeHandData"
LEGACY_DATA_DIR_NAME = "ForgeHand"
# The install config file's name, written by firstrun next
# to the program (firstrun.CONFIG_NAME). It is repeated
# here because firstrun imports this module, not the other
# way around; a test pins the two names together.
PROGRAM_CONFIG_NAME = "forgehand.json"
# The dxgi.dll in the game folder leaves this file in the
# data folder on the first launch where the ForgeHand
# program is missing, and only finishes the removal
# (deleting ForgeHand's own files, then renaming itself to
# dxgi.dll.forgehand-disabled) on a second launch in a row
# where the program is still missing. A routine Vortex
# purge, or an antivirus quarantine of the program file,
# therefore restores the game to vanilla but does not wipe
# the install. Any run of the program itself clears the
# mark again.
ABSENT_MARK_NAME = "cleanup-absent.txt"
# The run lock: a file in the data folder holding the time it
# was taken, held by apply, restore and sync while they work.
# A lock younger than LOCK_STALE_SECONDS counts as held; an
# older one is stale and may be taken over. The holder
# refreshes the stamp every LOCK_HEARTBEAT_SECONDS while its
# run is alive, and the stale window is four heartbeats:
# twenty minutes without a refresh means the run is really
# gone, so a takeover only ever lands on a dead run, never
# on a slow one still working through a very large forge.
# The window used to be two hours; with the dxgi.dll turning
# every failed sync into a stopped launch, a crashed run
# would have locked the game out for that whole stretch.
LOCK_NAME = "forgehand.lock"
LOCK_HEARTBEAT_SECONDS = 5 * 60
LOCK_STALE_SECONDS = 4 * LOCK_HEARTBEAT_SECONDS
# Pauses between retries when a file copy, swap or hash read
# meets a sharing lock (an antivirus scan, or the store client
# holding the forge open for a moment). The pauses add up to
# about ten seconds before the run gives up.
INSTALL_RETRY_DELAYS = (1, 2, 3, 4)

_STEM_RE = re.compile(r"^(\d+)_-_(.+)$")


class HandlerError(Exception):
    pass


class RunLockHeldError(HandlerError):
    """The run lock is held by a live run.

    Raised only by RunLock.acquire, and only for the one
    case where the lock file holds a fresh stamp: another
    run is in progress right now. Every other way of
    failing to take the lock (a folder in its place, an
    unreadable file, racers repeatedly arriving first) is
    a plain HandlerError. The sync command tells the two
    apart through this type: a live holder means a sync is
    already running, so a second sync stands down instead
    of counting as a failure. A stale lock never raises
    this: it is taken over and the run goes ahead.
    """


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _size_text(count) -> str:
    """A byte count in plain units, for messages."""
    if count >= 1024 ** 3:
        return f"{count / 1024 ** 3:.1f} GB"
    if count >= 1024 ** 2:
        return f"{count / 1024 ** 2:.1f} MB"
    if count >= 1024:
        return f"{count / 1024:.1f} KB"
    return f"{count} bytes"


def forge_key(forge_relpath: str) -> str:
    """The identity of a forge: its relative path with slashes
    normalized and letter case folded.

    On Windows the same forge can be named with either slash
    and in any letter case (a path the user typed against one
    the discovery walk found, for example), and every one of
    those names is the same file. Identity comparisons, dict
    keys, journal and build file names, and backup names all
    use this folded form, so one forge can never end up with
    two journals or two backups. The path used to open the
    file keeps the case it was found or given in; only the
    identity is folded.
    """
    return forge_relpath.replace("\\", "/").casefold()


def _forge_file_stem(forge_relpath: str) -> str:
    """The forge identity as a file name part: journal, build
    and backup files are named with this."""
    return forge_key(forge_relpath).replace("/", "__")


def clear_readonly(path) -> None:
    """Clear a file's read-only flag, best effort.

    A read-only file cannot be unlinked or replaced on
    Windows, so one read-only shortcut or forge would abort
    an install or a swap halfway through. ForgeHand clears the
    flag on a file it owns or recorded before it unlinks or
    replaces that file. A failure here is not raised: the
    operation that follows reports its own error.
    """
    try:
        mode = os.stat(path).st_mode
        os.chmod(path, mode | stat.S_IWRITE)
    except OSError:
        pass


@dataclass
class Conflict:
    entry_number: int
    entry_name: str
    file_id: int
    contenders: list  # mod labels, in load order
    winner: str       # mod label


@dataclass
class ApplyResult:
    ok: bool
    message: str
    entries_changed: list = field(default_factory=list)
    conflicts: list = field(default_factory=list)


@dataclass
class RestoreResult:
    ok: bool
    message: str


@dataclass
class Refusal:
    name: str    # payload file name
    reason: str  # plain language; also written to the log


@dataclass
class SyncResult:
    ok: bool
    action: str  # "applied", "restored", or "none"
    message: str
    conflicts: list = field(default_factory=list)
    refused: list = field(default_factory=list)
    # True only when the sync never started because the
    # run lock is held by a live run: another sync is
    # already in progress. The sync command maps this one
    # outcome, and no other failure, to its own exit code.
    already_running: bool = False


class RunLock:
    """The run lock for one data folder.

    The lock is a small file holding the time it was taken.
    Taking the lock is an atomic create (O_CREAT with
    O_EXCL): two runs racing for the same data folder cannot
    both win, where a read-then-write check let both through.
    Taking a lock whose file is younger than
    LOCK_STALE_SECONDS fails with a plain message; an older
    file is stale (its run finished without removing it, or
    stopped) and is taken over by removing it and retrying
    the atomic create. While a run holds the lock, a
    heartbeat thread refreshes the stamp every
    LOCK_HEARTBEAT_SECONDS, so a run that is merely slow is
    never mistaken for a stopped one. Release removes the
    file, and only when it still holds this lock's own stamp,
    so a lock that was taken over in the meantime is never
    removed from under its new holder.
    """

    def __init__(self, data_dir):
        self.path = Path(data_dir) / LOCK_NAME
        self._stamp = None
        self._stop = threading.Event()
        self._thread = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _attempt in range(10):
            if self.path.is_dir():
                # A folder where the lock file belongs can
                # never be a lock. An empty one is removed and
                # the create retried; one that cannot be
                # removed is a plain failure, not a crash.
                try:
                    self.path.rmdir()
                except OSError:
                    raise HandlerError(
                        "a folder sits where the ForgeHand run "
                        f"lock file belongs ({self.path}) and "
                        "could not be removed, so no run can "
                        "start until it is out of the way")
                continue
            now = time.time()
            try:
                fd = os.open(self.path,
                             os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                stamp = self._read_stamp()
                if stamp is not None:
                    # A stamp more than a small skew allowance
                    # in the future is clamped to now before
                    # it is aged, the same rule the dxgi.dll
                    # applies: a clock set forward during a
                    # run, or a hand edited lock file, must
                    # not make a lock fresh forever.
                    now = time.time()
                    if stamp - now > 60:
                        stamp = now
                if stamp is not None and \
                        time.time() - stamp < LOCK_STALE_SECONDS:
                    raise RunLockHeldError(
                        self._blocked_message(stamp))
                # Stale, or unreadable with an old modification
                # time: take it over and retry the atomic
                # create, so a racer doing the same cannot
                # also win.
                self._remove_lock_file()
                continue
            except OSError as e:
                raise HandlerError(
                    f"the run lock could not be taken: {e}")
            try:
                os.write(fd, f"{now}\n".encode("ascii"))
            finally:
                os.close(fd)
            self._stamp = now
            self._start_heartbeat()
            return
        raise HandlerError(
            "the run lock could not be taken; another run "
            "kept arriving first, so try again")

    def _blocked_message(self, stamp) -> str:
        clears = datetime.fromtimestamp(
            stamp + LOCK_STALE_SECONDS).strftime("%H:%M")
        return ("another ForgeHand run is in progress; wait "
                "for it to finish and try again. If that run "
                "stopped without finishing, this block clears "
                f"on its own by about {clears}")

    def _remove_lock_file(self) -> None:
        try:
            clear_readonly(self.path)
            self.path.unlink(missing_ok=True)
        except OSError:
            pass

    def _read_stamp(self):
        try:
            return float(
                self.path.read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            pass
        try:
            return self.path.stat().st_mtime
        except OSError:
            return None

    def _start_heartbeat(self) -> None:
        self._stop.clear()

        def beat():
            while not self._stop.wait(LOCK_HEARTBEAT_SECONDS):
                self._refresh_stamp()

        self._thread = threading.Thread(
            target=beat, daemon=True,
            name="forgehand-lock-heartbeat")
        self._thread.start()

    def _refresh_stamp(self) -> None:
        stamp = self._stamp
        if stamp is None:
            return
        try:
            current = float(
                self.path.read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            return
        if current != stamp:
            # The lock was taken over; it belongs to another
            # run now and is not this one's to refresh.
            return
        now = time.time()
        try:
            self.path.write_text(f"{now}\n", encoding="ascii",
                                 newline="")
        except OSError:
            return
        self._stamp = now

    def release(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=1)
        stamp, self._stamp = self._stamp, None
        if stamp is None:
            return
        try:
            current = float(
                self.path.read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            return
        if current != stamp:
            # The file now holds a newer lock, taken over
            # after this one went stale; it belongs to that
            # run, not to this one.
            return
        # The same clearing path the takeover uses: a
        # read-only lock file cannot be unlinked on Windows,
        # so the flag comes off first.
        self._remove_lock_file()


def expand_sources(paths) -> list:
    """Turn mod arguments into an ordered list of payload files.

    Each argument is a .data file or a folder. A folder contributes
    its .data files in name order, at the position the folder was
    given. The resulting order is the load order.
    """
    out = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            files = [c for c in p.iterdir()
                     if c.is_file() and c.suffix.lower() == ".data"]
            out.extend(sorted(files, key=lambda c: c.name))
        elif p.is_file():
            out.append(p)
        else:
            raise HandlerError(f"mod path not found: {p}")
    return out


def backup_path_for(data_dir, forge_relpath: str) -> Path:
    """Where the vanilla backup for one forge lives."""
    return Path(data_dir) / "backup" / (
        _forge_file_stem(forge_relpath) + ".vanilla")


_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def _hash_shape_ok(value, allow_empty) -> bool:
    """Whether a hash field holds the shape the cleanup
    record's reader requires: a string of exactly 64 hex
    characters, or, when allow_empty is set, the empty
    string."""
    if not isinstance(value, str):
        return False
    if value == "":
        return allow_empty
    return len(value) == 64 and \
        all(c in _HEX_DIGITS for c in value)


def cleanup_entry_valid(entry) -> bool:
    """Whether one cleanup record forge entry holds the
    shape the dxgi.dll's parser requires: game_file and
    backup non-empty strings, vanilla_sha256 exactly 64
    hex characters, and applied_sha256 a string that is
    empty or 64 hex characters. The DLL fails the whole
    record over one entry that breaks the shape, so the
    writer validates every entry it emits, whether the
    entry was carried forward from the previous record or
    rebuilt from a journal, and drops the ones that fail
    instead of emitting them."""
    if not isinstance(entry, dict):
        return False
    if not isinstance(entry.get("game_file"), str) \
            or not entry["game_file"]:
        return False
    if not isinstance(entry.get("backup"), str) \
            or not entry["backup"]:
        return False
    if not _hash_shape_ok(entry.get("vanilla_sha256"), False):
        return False
    if not _hash_shape_ok(entry.get("applied_sha256"), True):
        return False
    return True


def read_cleanup_record(data_dir):
    """The self-removal record in the data folder, or None.

    The record is what the dxgi.dll in the game folder works
    from on the day the ForgeHand program itself is deleted
    (by hand, or by a mod manager removing the deployed
    files): per forge it says where the game file and the
    vanilla backup are, and which hash each restored forge
    must match. It lives in the data folder precisely so it
    survives the program folder being deleted. The bootstrap
    writes the install fields (see firstrun); the handler keeps the
    forge list in step with the journals. A record that
    cannot be read counts as no record: the forge list is
    rebuilt from the journals on the next handler run.
    """
    path = Path(data_dir) / CLEANUP_NAME
    if not path.exists():
        return None
    try:
        # Bytes and an explicit decode, never text mode: text
        # mode translates line endings on some systems, and
        # this file's exact format is part of the dxgi.dll's
        # text format (see write_cleanup_record).
        data = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def cleanup_record_damage(data_dir):
    """Why the cleanup record cannot be read, or None.

    None means the record is absent (nothing to report) or
    readable. A record that exists but does not parse is
    damage worth a log line: read_cleanup_record treats it as
    no record, which would otherwise quietly drop the
    install fields the install record holds.
    """
    path = Path(data_dir) / CLEANUP_NAME
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, ValueError) as e:
        return str(e)
    if not isinstance(data, dict):
        return "the file does not hold a record"
    return None


def _fsync(path) -> None:
    """Force a file (or, where the system allows, a folder) to
    disk, best effort.

    A rename alone does not promise the bytes survive a power
    cut: the journal, the backup and the cleanup record are
    only worth what they claim if their contents and the
    rename itself are on disk before the next step trusts
    them. A failure here is not raised; the write that follows
    reports its own errors.
    """
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


REPLACE_RETRY_DELAYS = (0.25, 0.5, 0.5, 0.75)


def _replace_with_retry(tmp, path) -> None:
    """os.replace with a short retry for a briefly held file.

    On Windows, replacing a file another process holds open
    for a moment (a scanner, or the store client verifying
    the game) raises PermissionError, where the same replace
    a moment later succeeds. The record writers use this so a
    brief hold does not fail a whole run; the delays add up
    to about two seconds, and a PermissionError that outlasts
    them surfaces unchanged.
    """
    last_error = None
    for attempt in range(len(REPLACE_RETRY_DELAYS) + 1):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as e:
            last_error = e
            if attempt < len(REPLACE_RETRY_DELAYS):
                time.sleep(REPLACE_RETRY_DELAYS[attempt])
    raise last_error


def write_cleanup_record(data_dir, record) -> None:
    # The dxgi.dll reads this file with a structural parser:
    # it checks the top level shape, requires the record
    # version to be the one it knows, and looks each forge
    # entry's fields up by name (game_file, backup,
    # vanilla_sha256, applied_sha256), in any order, with
    # the hashes validated by shape (vanilla exactly 64 hex
    # characters, applied empty or 64 hex). Formatting and
    # field order are not part of the contract; the field
    # names, the string shapes, the hash shapes and the
    # version are. Do not change those without changing the
    # DLL to match; the round trip test in
    # tests/test_setup.py pins the writer's side of it.
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / CLEANUP_NAME
    tmp = path.with_name(path.name + ".tmp")
    if tmp.exists():
        clear_readonly(tmp)
    # newline="" stops text mode translating line endings on
    # write, so the file the DLL scans holds the same
    # bytes on every system. ensure_ascii is load bearing,
    # not a default left in place: the DLL opens this
    # file as system ANSI text, so a non-ASCII path has to
    # travel as a \uXXXX escape, which the DLL's scanner
    # decodes, rather than as raw UTF-8 bytes it would read
    # as other letters.
    tmp.write_text(json.dumps(record, indent=2,
                              ensure_ascii=True),
                   encoding="utf-8", newline="")
    _fsync(tmp)
    # Replacing a read-only file fails on Windows (it works on
    # Linux, where only the folder's permissions matter), so
    # the flag comes off the old record first, the same as the
    # backup and swap writers do.
    if path.exists():
        clear_readonly(path)
    _replace_with_retry(tmp, path)
    _fsync(data_dir)


def default_data_dir(game_dir) -> Path:
    """The data folder for a game folder when none was named.

    Versions up to 1.0 kept the data in a folder named
    "ForgeHand" inside the game folder. When that folder is
    there and the new one is not, the old folder is adopted
    by renaming it, so an existing install keeps its backups,
    journals and cleanup record. The rename is skipped when
    the old folder holds the deployed program itself (a
    forgehand.exe file) or an install record (a forgehand.json
    file), which is the collision the rename exists to
    escape: the program folder is named "forgehand", and on
    a case-insensitive filesystem (Windows) that is the
    same folder as "ForgeHand", so the installed program
    folder itself can be what this check finds. In that
    case the new folder is used and the program folder is
    left exactly as it is. One exception: when that merged
    folder holds handler state as well as the program (the
    1.x data and the 2.0.0 program landed in the same folder
    on Windows), the state is moved into the new folder
    first, so the journals, backups, Mods contents and
    cleanup record survive and only the program files stay
    behind. If the rename cannot be done,
    the old folder is used as it is rather than orphaning
    the state in it.
    """
    game_dir = Path(game_dir)
    new = game_dir / DATA_DIR_NAME
    if new.exists():
        return new
    legacy = game_dir / LEGACY_DATA_DIR_NAME
    if legacy.is_dir():
        if (legacy / "forgehand.exe").exists() \
                or (legacy / PROGRAM_CONFIG_NAME).exists():
            # The merged folder: on a case-insensitive
            # filesystem the deployed program folder and a
            # leftover 1.x data folder are this one folder,
            # so it can hold handler state alongside the
            # program. That state is adopted, not abandoned:
            # leaving it behind would orphan the journals and
            # the vanilla backups, and the next apply would
            # back up whatever forge is currently installed
            # (possibly a built one) as the vanilla original.
            if _legacy_folder_holds_state(legacy):
                _adopt_merged_state(legacy, new)
            return new
        try:
            os.replace(legacy, new)
            return new
        except OSError:
            return legacy
    return new


# File and folder names that are handler state when they sit
# in a legacy data folder, as opposed to program files. The
# journal and build patterns are matched by glob in
# _legacy_folder_holds_state and _adopt_merged_state.
_STATE_FILE_NAMES = (CLEANUP_NAME, LOG_NAME, LOCK_NAME,
                     ABSENT_MARK_NAME)
_STATE_DIR_NAMES = ("backup", "Mods")


def _legacy_state_entries(folder):
    """The handler state entries inside a legacy folder:
    journals, the backup folder, the Mods folder, the cleanup
    record, and the lock, log and absence mark, as paths."""
    folder = Path(folder)
    entries = []
    for name in _STATE_FILE_NAMES:
        path = folder / name
        if path.exists():
            entries.append(path)
    for name in _STATE_DIR_NAMES:
        path = folder / name
        if path.is_dir():
            entries.append(path)
    entries.extend(sorted(folder.glob("journal*.json")))
    entries.extend(sorted(folder.glob("build*.forge")))
    entries.extend(sorted(folder.glob("shortcut-original*")))
    return entries


def _legacy_folder_holds_state(folder) -> bool:
    return bool(_legacy_state_entries(folder))


def _adopt_merged_state(legacy, new) -> None:
    """Move the handler state out of a merged legacy and
    program folder into the new data folder, leaving the
    program files exactly where they are.

    Best effort per entry: a state entry that cannot be moved
    is left in place rather than failing the run that asked
    for the data folder. Mods contents are moved file by
    file into a Mods folder in the new folder, and the backup
    folder likewise, so a folder of that name the new data
    folder already holds is merged into, never replaced.
    """
    legacy = Path(legacy)
    new = Path(new)
    try:
        new.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    for entry in _legacy_state_entries(legacy):
        target = new / entry.name
        try:
            if entry.is_dir() and target.is_dir():
                for child in sorted(entry.iterdir()):
                    _move_entry(child, target / child.name)
                try:
                    entry.rmdir()
                except OSError:
                    pass
            else:
                _move_entry(entry, target)
        except OSError:
            continue


def _move_entry(entry, target) -> None:
    if Path(target).exists():
        return
    try:
        os.replace(entry, target)
    except OSError:
        shutil.move(str(entry), str(target))


def clear_cleanup_absence(data_dir) -> None:
    """Clear the dxgi.dll's program-missing mark.

    The program is running, so the program is by definition
    not missing: any absence the DLL recorded belongs to
    a stretch that has now ended. Best effort; a mark that
    cannot be removed must never fail the work at hand.
    """
    try:
        (Path(data_dir) / ABSENT_MARK_NAME).unlink(missing_ok=True)
    except OSError:
        pass


def parse_payload_name(filename: str):
    """Split a payload file name into (entry number, entry name).

    Either part can be None. The numbered community name
    (2185_-_ACVI_CHR_P_JacobFrye.data) gives both, a bare number
    (2185.data) gives only the number, and anything else is treated
    as an entry name on its own.
    """
    stem = (filename[:-5] if filename.lower().endswith(".data")
            else Path(filename).stem)
    m = _STEM_RE.match(stem)
    if m:
        return int(m.group(1)), m.group(2)
    if stem.isdigit():
        return int(stem), None
    return None, stem


class Handler:
    def __init__(self, game_dir, forge_relpath=DEFAULT_FORGE, data_dir=None):
        self.game_dir = Path(game_dir)
        self.forge_relpath = forge_relpath
        self.forge_path = self.game_dir / Path(forge_relpath)
        self.data_dir = (Path(data_dir) if data_dir
                         else default_data_dir(self.game_dir))
        key = _forge_file_stem(forge_relpath)
        self.backup_path = backup_path_for(self.data_dir,
                                           forge_relpath)
        # The default forge keeps the original journal name, so a
        # data folder from before multi-forge support keeps working.
        # Every other forge gets a journal of its own, named after
        # the forge, and a build file of its own so two forges are
        # never written through the same scratch file. Both the
        # default check and the names use the folded forge
        # identity, so the same forge named in a different case
        # still lands on the same journal and build file.
        if forge_key(forge_relpath) == forge_key(DEFAULT_FORGE):
            self.journal_path = self.data_dir / JOURNAL_NAME
            self.build_path = self.data_dir / "build.forge"
        else:
            self.journal_path = self.data_dir / ("journal-" + key + ".json")
            self.build_path = self.data_dir / ("build-" + key + ".forge")
        self.log_path = self.data_dir / LOG_NAME
        self._lock = None
        self._use_bundled_helper()

    def _acquire_lock(self):
        """Take this data folder's run lock; return a release
        callable that must run on every exit path.

        A handler that already holds the lock (a sync calling
        its own apply or restore, say) gets a release that does
        nothing: the outer call keeps holding it. Status never
        takes the lock, so it can always be read, even while a
        run is in progress.
        """
        if self._lock is not None:
            return lambda: None
        lock = RunLock(self.data_dir)
        lock.acquire()
        self._lock = lock

        def release():
            self._lock = None
            lock.release()

        return release

    def _use_bundled_helper(self):
        # Deliberately a no-op. forge.py finds the LZO1X-999
        # helper bundled with the program itself, and an
        # explicit FORGE_LZO999 in the environment outranks
        # that. An earlier version also trusted a helper binary
        # found in the data folder; that folder is where
        # downloaded mod files go, so a file planted there must
        # never become a program ForgeHand runs.
        return

    # ---------- log and journal ----------

    def log(self, message: str) -> None:
        # Logging must never raise: apply, restore and sync
        # call this inside their own error handlers, and a
        # logging failure (an unwritable data folder, say)
        # escaping there would hide the real failure behind a
        # crash. A message that cannot be written is dropped.
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime(
                "%Y-%m-%d %H:%M:%S UTC")
            # newline="" keeps the log's line endings plain LF on
            # every system, instead of the platform's own ending.
            with self.log_path.open("a", encoding="utf-8",
                                    newline="") as f:
                f.write(f"[{stamp}] {message}\n")
        except Exception:
            pass

    def _read_journal(self):
        if not self.journal_path.exists():
            return None
        try:
            journal = json.loads(
                self.journal_path.read_bytes().decode("utf-8"))
        except (OSError, ValueError) as e:
            raise HandlerError(
                f"the journal file is damaged and cannot be read: {e}")
        if not isinstance(journal, dict):
            raise HandlerError(
                "the journal file is damaged and cannot be read: "
                "it does not hold a journal record")
        return journal

    def _write_journal(self, journal) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        journal["updated_at"] = datetime.now(timezone.utc).isoformat()
        tmp = self.journal_path.with_name(self.journal_path.name + ".tmp")
        if tmp.exists():
            clear_readonly(tmp)
        tmp.write_text(json.dumps(journal, indent=2), encoding="utf-8",
                       newline="")
        _fsync(tmp)
        # Replacing a read-only file fails on Windows; see
        # write_cleanup_record.
        if self.journal_path.exists():
            clear_readonly(self.journal_path)
        os.replace(tmp, self.journal_path)
        _fsync(self.data_dir)
        self._refresh_cleanup_record()

    def _refresh_cleanup_record(self) -> None:
        """Keep the cleanup record's forge list in step with
        the journals in the data folder.

        The dxgi.dll uses that list, and nothing else,
        to put every touched forge back if the ForgeHand
        program is deleted. Best effort: a record that cannot
        be written must never fail the work the journal write
        belongs to, so failures are only logged. Fields the
        install record owns are preserved as they are;
        only the forge list is rebuilt here.
        """
        try:
            # The handler only runs while the program exists,
            # so any absence the DLL marked has ended.
            clear_cleanup_absence(self.data_dir)
            damage = cleanup_record_damage(self.data_dir)
            if damage is not None:
                self.log("the cleanup record is damaged and "
                         f"cannot be read ({damage}); it is "
                         "being rebuilt from the journals, and "
                         "any install details recorded in it "
                         "are lost")
            record = read_cleanup_record(self.data_dir) or {}
            # This writer writes the 2.0.0 record shape, so
            # it stamps the 2.0.0 record version even over a
            # record a 1.x install left behind.
            record["version"] = CLEANUP_RECORD_VERSION
            record.setdefault("game_dir", str(self.game_dir))
            record.setdefault("data_dir", str(self.data_dir))
            # What the record already says about each forge,
            # kept aside before the list is rebuilt. A forge
            # whose journal cannot be read keeps its previous
            # entry: dropping it would leave the DLL
            # unable to put that forge back if the program is
            # deleted, which is the one thing the record
            # exists for.
            previous = {}
            for entry in record.get("forges") or []:
                if isinstance(entry, dict) and entry.get("forge"):
                    if not cleanup_entry_valid(entry):
                        # A carried entry the DLL's parser
                        # would fail the whole record over is
                        # dropped here, with a log line naming
                        # the forge, instead of being emitted
                        # again by every refresh.
                        self.log(
                            "the cleanup record entry for "
                            f"{entry['forge']} is damaged (its "
                            "game file, backup or hashes do not "
                            "hold the shapes the record "
                            "requires), so it was dropped from "
                            "the record; that forge keeps its "
                            "journal and its backup")
                        continue
                    previous[forge_key(entry["forge"])] = entry
            # Journals are keyed by the folded forge identity:
            # two journal files naming the same forge in
            # different cases (written before the identity was
            # folded, say) still describe one forge, and the
            # record names it once.
            by_key = {}
            for path in sorted(self.data_dir.glob("journal*.json")):
                try:
                    journal = json.loads(
                        path.read_bytes().decode("utf-8"))
                except (OSError, ValueError) as e:
                    self.log(f"the journal file {path.name} is "
                             f"damaged and cannot be read ({e}); "
                             "the cleanup record keeps what it "
                             "already had for that forge")
                    continue
                rel = journal.get("forge")
                vanilla = journal.get("vanilla_sha256")
                if not rel or not vanilla:
                    continue
                # The DLL's parser looks each entry's fields
                # up by name, in any order (see
                # write_cleanup_record); what it pins is the
                # shape: applied_sha256 is always a string,
                # empty when no build is in place, so the key
                # is present in every entry: the cleanup
                # restores a forge only when the game file
                # still holds the vanilla bytes or exactly
                # this build, and leaves a file that matches
                # neither (a game update or repair) untouched.
                # A journal whose values break that shape (a
                # damaged or hand edited journal) produces no
                # entry at all: emitting it would make the
                # DLL fail the whole record, so the forge is
                # dropped from the record with a log line
                # naming it, and its journal and backup are
                # kept.
                entry = {
                    "forge": rel,
                    "game_file": str(self.game_dir / Path(rel)),
                    "backup": str(backup_path_for(self.data_dir,
                                                  rel)),
                    "vanilla_sha256": vanilla,
                    "applied_sha256":
                        journal.get("applied_sha256") or "",
                    "state": journal.get("state") or ""}
                if not cleanup_entry_valid(entry):
                    self.log(
                        f"the journal for {rel} holds values "
                        "that do not fit the cleanup record's "
                        "shapes (its hashes are not 64 hex "
                        "characters), so no record entry was "
                        "written for that forge; its journal "
                        "and its backup were kept")
                    continue
                by_key[forge_key(rel)] = entry
            # Forges no readable journal accounted for keep
            # the entry the record already had (see above).
            for key, entry in previous.items():
                by_key.setdefault(key, entry)
            record["forges"] = list(by_key.values())
            write_cleanup_record(self.data_dir, record)
        except Exception as e:
            try:
                self.log("the cleanup record could not be "
                         f"updated: {e}")
            except Exception:
                pass

    def _new_journal(self):
        return {"version": 1,
                "game_dir": str(self.game_dir),
                "forge": self.forge_relpath,
                "state": "idle",
                "vanilla_sha256": None,
                "applied_sha256": None,
                "pending_sha256": None,
                "forge_size": None,
                "forge_mtime_ns": None,
                "mods": [],
                "last_error": None}

    def _record_error(self, message: str) -> None:
        # Best effort only: recording a failure must never hide the
        # failure itself behind a second one.
        try:
            journal = self._read_journal()
            if journal is not None:
                journal["last_error"] = message
                self._write_journal(journal)
        except Exception:
            pass

    # ---------- backup ----------

    def _write_backup_from(self, src: Path, expected: str) -> None:
        self.backup_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.backup_path.with_name(self.backup_path.name + ".tmp")
        if tmp.exists():
            clear_readonly(tmp)
        shutil.copyfile(src, tmp)
        if sha256_file(tmp) != expected:
            tmp.unlink(missing_ok=True)
            raise HandlerError(
                "the backup copy does not match the hash of the file "
                "it was copied from, so it was thrown away")
        _fsync(tmp)
        if self.backup_path.exists():
            clear_readonly(self.backup_path)
        os.replace(tmp, self.backup_path)
        _fsync(self.backup_path.parent)

    def _require_good_backup(self, journal) -> None:
        vanilla = journal.get("vanilla_sha256")
        if vanilla is None or not self.backup_path.exists():
            raise HandlerError("there is no vanilla backup to restore from")
        if sha256_file(self.backup_path) != vanilla:
            raise HandlerError(
                "the vanilla backup does not match its recorded hash, "
                "so it cannot be trusted")

    def _ensure_backup(self, journal):
        """Make sure a verified vanilla backup exists; return journal."""
        vanilla = journal.get("vanilla_sha256")
        if vanilla is not None:
            if self.backup_path.exists() and \
                    sha256_file(self.backup_path) == vanilla:
                return journal
            if self.forge_path.exists() and \
                    sha256_file(self.forge_path) == vanilla:
                self._write_backup_from(self.forge_path, vanilla)
                self.log("the backup was missing or damaged and the "
                         "game file still holds the vanilla forge, so "
                         "the backup was rewritten from it")
                return journal
            raise HandlerError(
                "the vanilla backup is missing or does not match its "
                "recorded hash, and the game file is not the vanilla "
                "forge, so there is no safe way to go on")
        if not self.forge_path.exists():
            raise HandlerError(f"game forge not found: {self.forge_path}")
        digest = sha256_file(self.forge_path)
        self._write_backup_from(self.forge_path, digest)
        journal["vanilla_sha256"] = digest
        self._write_journal(journal)
        self.log(f"backed up the vanilla forge ({self.forge_relpath}), "
                 f"sha256 {digest}")
        return journal

    # ---------- swapping ----------

    def _install_file(self, src: Path, dst: Path) -> None:
        """Put src's bytes at dst, atomically from dst's point of view.

        Copies to a temporary file in dst's folder, then renames over
        dst. src itself is never moved, so the backup survives being
        installed from.

        A sharing lock on either file (an antivirus scan, or
        the store client holding the forge open for a moment)
        is the most common transient failure on a real machine,
        so a PermissionError is retried a few times over about
        ten seconds before the run gives up; see
        INSTALL_RETRY_DELAYS.
        """
        tmp = dst.with_name(dst.name + ".forgehand-new")
        last_error = None
        for attempt in range(len(INSTALL_RETRY_DELAYS) + 1):
            try:
                if tmp.exists():
                    clear_readonly(tmp)
                shutil.copyfile(src, tmp)
                # The copy is forced to disk before the
                # replace: without this the swap can be
                # renamed into place while its bytes are
                # still only in the page cache, and a power
                # cut leaves a torn forge under a journal
                # that claims a completed, hash checked swap.
                # The post-swap hash would have been read
                # from the same cache, so it proves nothing
                # about what is on disk until this is done.
                _fsync(tmp)
                if dst.exists():
                    clear_readonly(dst)
                os.replace(tmp, dst)
                return
            except PermissionError as e:
                last_error = e
                if attempt < len(INSTALL_RETRY_DELAYS):
                    time.sleep(INSTALL_RETRY_DELAYS[attempt])
        raise last_error

    def _hash_with_retry(self, path) -> str:
        """Hash a file, riding out a brief sharing lock the
        same way _install_file does. Used for the hash reads
        that check a file right after it was swapped in, where
        a scanner may still be holding it."""
        last_error = None
        for attempt in range(len(INSTALL_RETRY_DELAYS) + 1):
            try:
                return sha256_file(path)
            except PermissionError as e:
                last_error = e
                if attempt < len(INSTALL_RETRY_DELAYS):
                    time.sleep(INSTALL_RETRY_DELAYS[attempt])
        raise last_error

    def _recover(self, journal):
        """Settle a run that stopped mid swap. Returns the journal.

        The swap is atomic, so the game file holds either the old
        complete file or the new complete file. Hashing it says
        which: the pending result, the vanilla forge, or the
        build that was in place before the interrupted run are
        all known bytes and settle cleanly. A file that is
        missing entirely is put back from the verified backup.

        A file that exists but matches none of those is NOT
        settled by putting the backup over it. That is the
        crash-then-update case: the run stopped, and while it
        was stopped something else (a game update or repair)
        changed the file. Overwriting it with the old backup
        would silently undo that change, so recovery refuses
        with the same unknown-bytes message as the guard, the
        file is left exactly as it was, and the journal stays
        mid-swap for the user to sort out.
        """
        state = journal.get("state")
        if state not in ("applying", "restoring"):
            return journal
        self.log(f"a previous {state} run did not finish; checking the "
                 "game file before going on")
        current = (sha256_file(self.forge_path)
                   if self.forge_path.exists() else None)
        target = journal.get("pending_sha256")
        if current is not None and target is not None and current == target:
            if state == "applying":
                journal["applied_sha256"] = target
                journal["state"] = "applied"
                self._record_forge_stamp(journal)
            else:
                journal["applied_sha256"] = None
                journal["mods"] = []
                journal["state"] = "idle"
            journal["pending_sha256"] = None
            self._write_journal(journal)
            self.log("the game file already holds the finished result, "
                     "so that run counts as completed")
            return journal
        if current is not None and current == journal.get("vanilla_sha256"):
            journal["applied_sha256"] = None
            journal["mods"] = []
            journal["pending_sha256"] = None
            journal["state"] = "idle"
            self._write_journal(journal)
            self.log("the game file holds the vanilla forge, so that "
                     "run changed nothing")
            return journal
        if current is not None and \
                current == journal.get("applied_sha256"):
            # The interrupted swap never took effect: the file
            # still holds the build that was in place before
            # it, which is a known ForgeHand state.
            journal["pending_sha256"] = None
            journal["state"] = "applied"
            self._record_forge_stamp(journal)
            self._write_journal(journal)
            self.log("the game file still holds the build that was "
                     "in place before that run, so that run counts "
                     "as never having started")
            return journal
        if current is not None:
            raise HandlerError(
                f"the game file {self.forge_relpath} matches "
                "neither the recorded vanilla forge nor the build "
                "ForgeHand put in place, so it looks changed by "
                "something else (a game update or repair, for "
                "example). ForgeHand changed nothing and left the "
                "file exactly as it was")
        self._require_good_backup(journal)
        self._install_file(self.backup_path, self.forge_path)
        if sha256_file(self.forge_path) != journal["vanilla_sha256"]:
            raise HandlerError(
                "recovery failed: the game file still does not match "
                "the recorded vanilla hash after putting the backup back")
        journal["applied_sha256"] = None
        journal["mods"] = []
        journal["pending_sha256"] = None
        journal["state"] = "idle"
        self._write_journal(journal)
        self.log("the game file was missing, so the verified "
                 "vanilla backup was put back")
        return journal

    def _record_forge_stamp(self, journal) -> None:
        """Record the game file's size and modification time
        in the journal.

        The no-op sync branch compares these against the file
        on disk: while both still match, the file cannot have
        been rewritten, so the branch may skip hashing the
        whole forge and only hash the (much smaller) backup in
        full. Any rewrite changes at least the modification
        time, and a mismatch sends the branch back to the full
        hash.
        """
        try:
            st = self.forge_path.stat()
        except OSError:
            journal["forge_size"] = None
            journal["forge_mtime_ns"] = None
            return
        journal["forge_size"] = st.st_size
        journal["forge_mtime_ns"] = st.st_mtime_ns

    def _refuse_unknown_bytes(self, journal) -> None:
        """Stop when the game file holds bytes ForgeHand does
        not know.

        Once a vanilla hash is recorded, the file in the game
        folder has to be that vanilla forge or the build
        ForgeHand put in place. (An interrupted run is settled
        by _recover before this is called, so a pending result
        never reaches here.) Anything else means the file was
        changed by something outside ForgeHand: a game update
        or a repair through the store client is the usual
        cause. Building from the old backup over it, or putting
        the old vanilla back, would silently undo that change,
        so the run stops and the file is left exactly as it
        was. The removal path in dxgi.dll already works to this
        rule; the handler now does too.
        """
        vanilla = journal.get("vanilla_sha256")
        if vanilla is None:
            return
        if not self.forge_path.exists():
            raise HandlerError(
                f"game forge not found: {self.forge_path}")
        current = sha256_file(self.forge_path)
        if current == vanilla or \
                current == journal.get("applied_sha256"):
            return
        raise HandlerError(
            f"the game file {self.forge_relpath} matches "
            "neither the recorded vanilla forge nor the build "
            "ForgeHand put in place, so it looks changed by "
            "something else (a game update or repair, for "
            "example). ForgeHand changed nothing and left the "
            "file exactly as it was")

    # ---------- apply ----------

    def apply(self, mod_paths) -> ApplyResult:
        try:
            release = self._acquire_lock()
        except Exception as e:
            message = str(e) or e.__class__.__name__
            self.log(f"apply failed: {message}")
            return ApplyResult(False, message)
        try:
            return self._apply(list(mod_paths))
        except Exception as e:
            message = str(e) or e.__class__.__name__
            self.log(f"apply failed: {message}")
            self._record_error(message)
            return ApplyResult(False, message)
        finally:
            release()

    def _refuse_linked_forge(self) -> None:
        """Stop when the game forge is a link, not a file of
        its own.

        The swap replaces the path in the game folder, so a
        forge that is a symbolic link would be silently
        replaced by a regular file and the file it pointed at
        left holding the old bytes; the two would drift apart
        without anyone being told. A hard-linked forge (more
        than one name for the same file) has the same shape:
        another name would keep whatever bytes the swap was
        supposed to replace. Both are refused instead.
        """
        if self.forge_path.is_symlink():
            raise HandlerError(
                f"the game forge {self.forge_relpath} is a link "
                "to another file, not a file of its own. "
                "ForgeHand will not replace a link with a regular "
                "file; point the game at a real copy of the forge "
                "first")
        try:
            links = self.forge_path.stat().st_nlink
        except OSError:
            links = 1
        if links > 1:
            raise HandlerError(
                f"the game forge {self.forge_relpath} has more "
                "than one name on disk (a hard link), so changing "
                "it would change the other name too. ForgeHand "
                "left it alone; give the forge a name of its own "
                "first")

    def _resolve_entry(self, vanilla: Forge, src: Path):
        number, name = parse_payload_name(src.name)
        if number is not None:
            if number >= len(vanilla.entries):
                raise HandlerError(
                    f"{src.name}: entry {number} is not in the forge")
            entry = vanilla.entries[number]
            if name is not None and name != entry.name:
                # Windows file names are case-insensitive, so
                # a name that differs from the entry's only in
                # letter case is the same name everywhere else
                # in Windows; with the number already matching,
                # refusing it would read as a bug. A name-only
                # payload gets no such slack: the name is all
                # it has.
                if name.casefold() == entry.name.casefold():
                    self.log(
                        f"{src.name}: the name in the file name "
                        f"differs from entry {number} only in "
                        "letter case, which Windows treats as "
                        "the same name; going on")
                else:
                    raise HandlerError(
                        f"{src.name}: the name in the file name does not "
                        f"match entry {number} in the forge ({entry.name})")
            return entry
        matches = [e for e in vanilla.entries if e.name == name]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise HandlerError(
                f"{src.name}: no entry named {name} is in the forge")
        raise HandlerError(
            f"{src.name}: the name {name} matches more than one entry; "
            "use the numbered file name instead")

    def _require_free_space(self) -> None:
        """Fail up front when the game drive cannot hold the
        work an apply does.

        At the swap moment the drive holds the game forge, its
        backup, the finished build and the swap copy, so about
        three times the forge size has to be free beyond the
        forge itself. Finding out halfway through a copy would
        still settle safely, but the user would hear about it
        as a failed run instead of a plain not-enough-room
        message before anything moved.
        """
        try:
            forge_size = self.backup_path.stat().st_size
            free = shutil.disk_usage(self.game_dir).free
        except OSError:
            return
        needed = 3 * forge_size
        if free < needed:
            raise HandlerError(
                "there is not enough free space on the drive "
                "holding the game to apply these mods: the work "
                f"needs about {_size_text(needed)} free (roughly "
                "three copies of the forge) and only "
                f"{_size_text(free)} is free")

    def _check_bare_number_payload(self, vanilla, entry, src,
                                   container) -> None:
        """Check a bare-number payload against its entry's
        contents.

        A bare-number name (0001.data) carries no entry name to
        check it against, so the contents are the only check
        left: a payload whose resources share no id with the
        entry it names is almost always a payload for a
        different entry with a mistyped number, and merging it
        would land foreign resources in the wrong entry behind
        a success message.
        """
        try:
            base = DataContainer.parse(vanilla.extract_entry(entry))
        except ContainerError:
            # The merge step reports a non-container entry
            # itself; there is nothing to compare against here.
            return
        base_ids = {r.file_id for r in base.resources}
        if not base_ids & {r.file_id for r in container.resources}:
            raise HandlerError(
                f"{src.name}: this payload shares no resource "
                f"with entry {entry.number} ({entry.name}), so "
                "it does not look like a mod for that entry and "
                "was not applied. If it belongs to a different "
                "entry, rename the file with that entry's number")

    def _apply(self, mod_paths) -> ApplyResult:
        if not self.forge_path.exists():
            raise HandlerError(f"game forge not found: {self.forge_path}")
        self._refuse_linked_forge()
        journal = self._read_journal() or self._new_journal()
        journal = self._recover(journal)
        self._refuse_unknown_bytes(journal)
        journal = self._ensure_backup(journal)

        sources = expand_sources(mod_paths)
        if not sources:
            raise HandlerError("no mod payloads were given")
        self._require_free_space()

        vanilla = Forge.open(self.backup_path)
        grouped = {}  # entry number -> [(label, container)]
        for src in sources:
            entry = self._resolve_entry(vanilla, src)
            try:
                container = DataContainer.parse(src.read_bytes())
            except ContainerError as e:
                raise HandlerError(
                    f"{src.name}: this payload is not a resource "
                    f"container the handler can merge ({e})")
            number_part, name_part = parse_payload_name(src.name)
            if number_part is not None and name_part is None:
                self._check_bare_number_payload(vanilla, entry,
                                                 src, container)
            grouped.setdefault(entry.number, []).append((src.name, container))

        replacements = {}
        conflicts = []
        entries_changed = []
        for number in sorted(grouped):
            entry = vanilla.entries[number]
            base_bytes = vanilla.extract_entry(entry)
            try:
                base = DataContainer.parse(base_bytes)
            except ContainerError as e:
                raise HandlerError(
                    f"entry {number} ({entry.name}) does not hold a "
                    f"resource container, so mods cannot be merged "
                    f"into it ({e})")
            mods = grouped[number]
            merged, report = merge_containers(
                base, [c for _label, c in mods])
            labels = [label for label, _c in mods]
            for fid, contenders, winner in report.conflicts:
                record = Conflict(number, entry.name, fid,
                                  [labels[i] for i in contenders],
                                  labels[winner])
                conflicts.append(record)
                self.log(
                    f"conflict in entry {number} ({entry.name}): "
                    f"resource {fid} was changed by "
                    f"{', '.join(record.contenders)}; {record.winner} "
                    "wins because it is later in the load order")
            for fid, mi in report.added:
                self.log(f"entry {number} ({entry.name}): resource "
                         f"{fid} added by {labels[mi]}")
            for mi, fid in report.missing:
                self.log(f"entry {number} ({entry.name}): "
                         f"{labels[mi]} does not contain resource "
                         f"{fid} from the vanilla entry; the vanilla "
                         "resource was kept")
            merged_bytes = merged.rebuild()
            if merged_bytes == base_bytes:
                self.log(f"entry {number} ({entry.name}): the mods "
                         "make no change to this entry")
                continue
            replacements[number] = Forge.build_payload(merged_bytes)
            entries_changed.append(number)
            self.log(f"entry {number} ({entry.name}): rebuilt from "
                     f"{len(report.applied)} changed resource(s)")

        build_path = self.build_path
        vanilla.rebuild(build_path, replacements)
        built = Forge.open(build_path)
        if len(built.entries) != len(vanilla.entries):
            raise HandlerError(
                "the built forge has the wrong number of entries; "
                "it was not installed")
        for number in entries_changed:
            if built.verify_entry(built.entries[number]) == "broken":
                raise HandlerError(
                    f"the built forge failed its check on entry "
                    f"{number}; it was not installed")
        built_hash = sha256_file(build_path)

        mod_records = [{"source": str(p), "name": p.name,
                        "sha256": sha256_file(p)} for p in sources]
        current = sha256_file(self.forge_path)
        if built_hash == current:
            journal["state"] = "applied"
            journal["applied_sha256"] = built_hash
            journal["mods"] = mod_records
            journal["last_error"] = None
            self._record_forge_stamp(journal)
            self._write_journal(journal)
            self.log("the game forge already holds exactly this "
                     "build; nothing to swap")
            return ApplyResult(
                True, "the game forge already holds this build",
                entries_changed, conflicts)

        journal["state"] = "applying"
        journal["pending_sha256"] = built_hash
        self._write_journal(journal)
        # The unknown-bytes check runs again, immediately
        # before the swap: the build above can take minutes,
        # and a game update or repair landing in that window
        # must not be overwritten by a build made from the old
        # backup. The check at the top of the run cannot see
        # a change that had not happened yet.
        self._refuse_unknown_bytes(journal)
        try:
            self._install_file(build_path, self.forge_path)
        except OSError as e:
            self._recover(journal)
            raise HandlerError(
                f"could not put the built forge in place: {e}")
        if self._hash_with_retry(self.forge_path) != built_hash:
            self._recover(journal)
            raise HandlerError(
                "the game file does not match the built forge after "
                "the swap; the state was settled back to a known file")
        journal["state"] = "applied"
        journal["applied_sha256"] = built_hash
        journal["pending_sha256"] = None
        journal["mods"] = mod_records
        journal["last_error"] = None
        self._record_forge_stamp(journal)
        self._write_journal(journal)
        build_path.unlink(missing_ok=True)
        self.log(f"applied {len(sources)} mod payload(s); "
                 f"{len(entries_changed)} entry(ies) changed; "
                 f"game forge sha256 {built_hash}")
        return ApplyResult(
            True,
            f"applied {len(sources)} mod payload(s), "
            f"{len(entries_changed)} entry(ies) changed",
            entries_changed, conflicts)

    # ---------- restore ----------

    def restore(self) -> RestoreResult:
        try:
            release = self._acquire_lock()
        except Exception as e:
            message = str(e) or e.__class__.__name__
            self.log(f"restore failed: {message}")
            return RestoreResult(False, message)
        try:
            return self._restore()
        except Exception as e:
            message = str(e) or e.__class__.__name__
            self.log(f"restore failed: {message}")
            self._record_error(message)
            return RestoreResult(False, message)
        finally:
            release()

    def _restore(self) -> RestoreResult:
        journal = self._read_journal()
        if journal is None or (journal.get("vanilla_sha256") is None
                               and journal.get("state") == "idle"):
            return RestoreResult(
                True, "nothing to restore: ForgeHand has not changed "
                      "this forge")
        self._refuse_linked_forge()
        journal = self._recover(journal)
        self._refuse_unknown_bytes(journal)
        self._require_good_backup(journal)
        vanilla_hash = journal["vanilla_sha256"]
        if not self.forge_path.exists():
            raise HandlerError(f"game forge not found: {self.forge_path}")
        if sha256_file(self.forge_path) == vanilla_hash:
            journal["state"] = "idle"
            journal["applied_sha256"] = None
            journal["mods"] = []
            journal["forge_size"] = None
            journal["forge_mtime_ns"] = None
            journal["last_error"] = None
            self._write_journal(journal)
            self.log("the vanilla forge is already in place")
            return RestoreResult(True, "the vanilla forge is already "
                                       "in place")
        journal["state"] = "restoring"
        journal["pending_sha256"] = vanilla_hash
        self._write_journal(journal)
        # The unknown-bytes check runs again, immediately
        # before the swap, for the same reason as in apply:
        # a game update or repair that landed after the check
        # at the top of this run must not be put back over.
        self._refuse_unknown_bytes(journal)
        try:
            self._install_file(self.backup_path, self.forge_path)
        except OSError as e:
            self._recover(journal)
            raise HandlerError(
                f"could not put the vanilla forge back: {e}")
        if self._hash_with_retry(self.forge_path) != vanilla_hash:
            raise HandlerError(
                "the restored game file does not match the recorded "
                "vanilla hash")
        journal["state"] = "idle"
        journal["applied_sha256"] = None
        journal["pending_sha256"] = None
        journal["mods"] = []
        journal["forge_size"] = None
        journal["forge_mtime_ns"] = None
        journal["last_error"] = None
        self._write_journal(journal)
        self.log(f"vanilla forge restored and hash checked "
                 f"(sha256 {vanilla_hash})")
        return RestoreResult(
            True, "vanilla forge restored and hash checked")

    # ---------- sync (the launch trigger) ----------

    def sync(self, mods_dir) -> SyncResult:
        """Bring the game forge in line with a mods folder.

        This is the launch trigger's work. The payloads in the
        mods folder are compared with what the journal says is
        built into the game forge. If they match, nothing is
        done. If they differ, the forge is rebuilt from vanilla.
        If the folder is empty and a build is in place, vanilla
        is restored.
        """
        mods_dir = Path(mods_dir)
        # The mods folder is part of the install the docs
        # describe, so a missing one is made rather than
        # treated as an empty one the user has to know to
        # create by hand. Making it, and reading it, sit
        # inside the guarded region: a mods path blocked by a
        # file, or an unreadable folder, is a plain sync
        # failure, not an exception escaping past the launch
        # trigger. (This used to run before the guard, and the
        # single-forge route crashed where the multi-forge
        # route, which guards the same steps, failed plainly.)
        try:
            mods_dir.mkdir(parents=True, exist_ok=True)
            sources = expand_sources([mods_dir])
        except Exception as e:
            message = str(e) or e.__class__.__name__
            self.log(f"sync failed: {message}")
            return SyncResult(False, "none", message)
        return self._run_sync(sources)

    def sync_sources(self, sources) -> SyncResult:
        """Bring this forge in line with an explicit payload list.

        The list order is the load order. An empty list means the
        forge should hold no mods: if a build is in place, vanilla
        is restored. The multi-forge sync routes each payload in
        the mods folder to the one forge it belongs to and calls
        this once per forge.
        """
        return self._run_sync(list(sources))

    def _run_sync(self, sources) -> SyncResult:
        # A sync means the program ran, so any absence the
        # the DLL marked is over, even when this sync turns
        # out to have nothing to do and writes no journal.
        clear_cleanup_absence(self.data_dir)
        try:
            release = self._acquire_lock()
        except RunLockHeldError as e:
            message = str(e) or e.__class__.__name__
            self.log("another ForgeHand sync is already "
                     "running, so this sync is standing "
                     f"down: {message}")
            return SyncResult(False, "none", message,
                              already_running=True)
        except Exception as e:
            message = str(e) or e.__class__.__name__
            self.log(f"sync failed: {message}")
            return SyncResult(False, "none", message)
        try:
            return self._sync(sources)
        except Exception as e:
            message = str(e) or e.__class__.__name__
            self.log(f"sync failed: {message}")
            self._record_error(message)
            return SyncResult(False, "none", message)
        finally:
            release()

    def _sync(self, sources) -> SyncResult:
        # A missing or damaged cleanup record is healed
        # before anything else, even when this sync turns
        # out to have nothing to do: the refresh rebuilds the
        # forge list from the journals, and without it a
        # no-op sync would leave the record the self-removal
        # path depends on gone or broken indefinitely. A
        # healthy record is left untouched.
        if cleanup_record_damage(self.data_dir) is not None \
                or not (self.data_dir / CLEANUP_NAME).exists():
            self._refresh_cleanup_record()
        if not self.forge_path.exists():
            raise HandlerError(f"game forge not found: {self.forge_path}")
        journal = self._read_journal()
        if journal is not None:
            journal = self._recover(journal)
        state = (journal or {}).get("state", "idle")
        if not sources:
            if state == "applied":
                result = self.restore()
                if result.ok:
                    return SyncResult(True, "restored", result.message)
                return SyncResult(False, "none", result.message)
            vanilla = (journal or {}).get("vanilla_sha256")
            if vanilla is not None and \
                    sha256_file(self.forge_path) != vanilla:
                # An empty mods folder is not proof of vanilla:
                # when a vanilla hash is on record, check the
                # file against it before saying so. Certifying
                # a state that was never checked would hide an
                # outside change behind a success message.
                return SyncResult(
                    False, "none",
                    "no mods in the mods folder, but the game "
                    "file does not match the recorded vanilla "
                    "forge, so ForgeHand cannot say the game is "
                    "in its vanilla state; it was left exactly "
                    "as it was")
            return SyncResult(
                True, "none",
                "no mods in the mods folder; the game is in its "
                "vanilla state")
        current = [(p.name, sha256_file(p)) for p in sources]
        recorded = [(m.get("name"), m.get("sha256"))
                    for m in (journal or {}).get("mods", [])]
        if (state == "applied" and current == recorded
                and self._forge_matches_recorded_build(journal)):
            # Nothing to do is only a safe answer while the
            # vanilla backup is still there and still good:
            # it is the only way back if anything goes wrong
            # later, so a missing or damaged backup turns
            # this no-op into a failure the user hears about
            # now, not on the day a restore is needed.
            vanilla = (journal or {}).get("vanilla_sha256")
            if not self.backup_path.exists():
                raise HandlerError(
                    "the mod set is unchanged, but the vanilla "
                    "backup is missing from the data folder, so "
                    "there is no safe copy to restore from")
            if sha256_file(self.backup_path) != vanilla:
                raise HandlerError(
                    "the mod set is unchanged, but the vanilla "
                    "backup does not match its recorded hash, "
                    "so it cannot be trusted")
            return SyncResult(
                True, "none",
                "the mod set is unchanged; the built forge is "
                "already in place")
        result = self.apply(sources)
        if not result.ok:
            return SyncResult(False, "none", result.message)
        return SyncResult(True, "applied", result.message,
                          result.conflicts)

    def _forge_matches_recorded_build(self, journal) -> bool:
        """Whether the game file still holds the recorded
        build, for the no-op sync branch.

        Fast path first: the journal records the build's size
        and modification time from when it was put in place,
        and while both still match the file cannot have been
        rewritten, so the full hash may be skipped (the branch
        still hashes the backup in full). When either differs,
        or nothing was recorded, fall back to the full hash.
        """
        journal = journal or {}
        size = journal.get("forge_size")
        mtime_ns = journal.get("forge_mtime_ns")
        if size is not None and mtime_ns is not None:
            try:
                st = self.forge_path.stat()
            except OSError:
                st = None
            if st is not None and st.st_size == size and \
                    st.st_mtime_ns == mtime_ns:
                return True
        return sha256_file(self.forge_path) == \
            journal.get("applied_sha256")

    # ---------- status ----------

    def status(self) -> list:
        lines = [f"game folder: {self.game_dir}",
                 f"forge: {self.forge_relpath}"]
        if not self.forge_path.exists():
            lines.append("the game forge is not there")
            return lines
        current = sha256_file(self.forge_path)
        lines.append(f"game forge sha256: {current}")
        try:
            journal = self._read_journal()
        except HandlerError as e:
            lines.append(str(e))
            return lines
        if journal is None:
            lines.append("ForgeHand has not changed this game; the "
                         "forge is as it was installed")
            return lines
        state = journal.get("state")
        if state in ("applying", "restoring"):
            lines.append(f"a previous {state} run was interrupted; "
                         "the next apply or restore will sort it out "
                         "before doing anything else")
        vanilla = journal.get("vanilla_sha256")
        if vanilla is not None:
            if current == vanilla:
                lines.append("the vanilla forge is in place (its "
                             "hash matches the recorded original)")
            elif current == journal.get("applied_sha256"):
                lines.append("a forge built by ForgeHand is in place")
                for mod in journal.get("mods", []):
                    lines.append(f"  mod: {mod.get('name')}")
            else:
                lines.append("the forge on disk matches neither the "
                             "recorded vanilla nor a ForgeHand build; "
                             "ForgeHand will not change it until this "
                             "is sorted out")
            if self.backup_path.exists():
                mark = ("ok" if sha256_file(self.backup_path) == vanilla
                        else "HASH MISMATCH")
                lines.append(f"vanilla backup: present, {mark}")
            else:
                lines.append("vanilla backup: missing")
        if journal.get("last_error"):
            lines.append(f"last problem: {journal['last_error']}")
        return lines
