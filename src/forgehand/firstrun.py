"""Install record and first launch bootstrap.

ForgeHand has no setup step. Installing it is placing two
things in the game folder by hand (or by a Vortex deploy):
the package's dxgi.dll, and the forgehand program folder
next to it. From then on, the game's own loading of
dxgi.dll at each launch runs the handler in sync-only mode
first (see the sync command in cli.py), and the game only
starts when the sync succeeds.

On that first launch there is no install record yet, so the
handler bootstraps from its own location: when the program
is running from the forgehand folder inside the game folder
and the dxgi.dll in the game folder is ForgeHand's, it
writes the install record (a small config file next to the
program recording the game folder, the data folder, the
DLL and its SHA-256, and the program folder, so later
commands can find the game without --game) and its half of
the cleanup record in the data folder. The bootstrap copies
nothing and installs nothing: the files are already in
place, and it only records them.

A dxgi.dll that is already in the game folder and is not
ForgeHand's is never claimed: the bootstrap stops and says
so. ForgeHand's DLL is told apart from a foreign one by the
marker the DLL binary carries, or by a hash an existing
record already names; the mere presence of a file named
dxgi.dll proves nothing.

Migration from a 1.x install: versions 1.x wired the game's
desktop shortcut at a launcher script (ForgeHandLaunch.vbs)
in the game folder. When the bootstrap finds a 1.x install
(a version 1 or 2 config record, the launcher file in the
game folder, or a cleanup record carrying shortcut fields),
it undoes that wiring first: the game's original shortcut
goes back byte for byte from the copy the 1.x install kept
in the data folder, checked by hash, and the launcher file
is deleted. Only then is the record written. If the
shortcut cannot be put back, the bootstrap stops and says
why, with nothing half migrated and no record written.

The removal undo (remove_setup, used by uninstall in
cli.py) is the tidy undo while the program is still
installed: it undoes any 1.x wiring still present, removes
ForgeHand's dxgi.dll (when the DLL marker says it is
ForgeHand's, or its hash matches the recorded one; a file
with neither is left in place and
the message says so), and removes the config file. The
forges, the backups, and the rest of the data folder are
not touched. Uninstall (in cli.py) restores the forges
first, then runs this same undo, then removes ForgeHand's
own state files and, when the program is running from
outside the game folder, the installed program folder.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .handler import (CLEANUP_NAME, CLEANUP_RECORD_VERSION,
                      DEFAULT_FORGE, Handler, _replace_with_retry,
                      clear_cleanup_absence,
                      clear_readonly, default_data_dir,
                      read_cleanup_record, sha256_file,
                      write_cleanup_record)

CONFIG_NAME = "forgehand.json"
CONFIG_VERSION = 3
# The record versions that can still be read: 1 and 2 are
# the 1.x shortcut wiring records, kept readable for
# migration and uninstall; 3 is the DLL install record.
LEGACY_CONFIG_VERSIONS = (1, 2)
GAME_SHORTCUT_STEM = "Assassin's Creed Syndicate"
LAUNCHER_NAME = "ForgeHandLaunch.vbs"
LAUNCHER_MARKER = "ForgeHand launcher"
GAME_LAUNCH_URL = "uplay://launch/1875/0"
# The DLL contract with the native dxgi.dll (see cli.py's
# sync command): the DLL lives in the game folder, the
# handler in <game folder>/forgehand, the data in
# <game folder>/ForgeHandData. The sync contract version is
# recorded in the config so a later version can tell which
# contract an install was set up under.
DLL_NAME = "dxgi.dll"
# The marker byte string the dxgi.dll binary carries, as a
# referenced string literal in the DLL itself. Presence of a
# file named dxgi.dll proves nothing about whose it is; the
# marker is the positive identification, used wherever an
# install route would otherwise trust a file just for
# sitting in the game folder (the in-place route above all).
DLL_MARKER = b"ForgeHand/dxgi-proxy"
DISABLED_DLL_NAME = "dxgi.dll.forgehand-disabled"
PROGRAM_FOLDER_NAME = "forgehand"
# Version 1 was the first DLL contract: sync exit 0 lets
# the game start, any other exit stops it. Version 2 adds
# sync exit 3: another sync is already in progress, so the
# sync stood down and the game may still start.
SYNC_CONTRACT_VERSION = 2
# A 1.x install kept a byte for byte copy of the game's shortcut,
# under this name, in the data folder (1.x installs did; the
# migration restore copies it back). The name is kept so a
# 1.x record's copy is found where the 1.x setup put it.
SHORTCUT_COPY_PREFIX = "shortcut-original"
# Version 1.0 created a shortcut with this name; the
# migration path and the removal undo still know how to
# remove it.
OLD_SHORTCUT_FILE = "Assassin's Creed Syndicate (ForgeHand).lnk"


class SetupError(Exception):
    pass


@dataclass
class SetupResult:
    ok: bool
    message: str
    # kept for the shape callers already use; a 2.0 install
    # never touches a shortcut, so this is always None now
    shortcut_path: object = None


def program_dir() -> Path:
    """The folder the program lives in; the config sits there."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def _known_folder_path(folder_id_text):
    """The path of one of the shell's Known Folders, given
    its identifier, or None when it cannot be read.

    This is a platform seam, like read_shortcut: a Known
    Folder location is where Windows itself records the
    folder, which follows OneDrive folder backup and any
    other redirection of it. The tests replace the callers
    of this function with stand-ins, and drive this body
    itself with a stand-in shell, because the real call only
    works on Windows. Any failure returns None, so the
    caller falls back to the next source.
    """
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        import uuid

        # The folder identifier, as a 16 byte buffer in the
        # layout the shell expects for a folder identifier.
        folder_id = ctypes.create_string_buffer(
            uuid.UUID(folder_id_text).bytes_le, 16)
        found = ctypes.c_wchar_p()
        shell32 = ctypes.windll.shell32
        shell32.SHGetKnownFolderPath.restype = ctypes.c_long
        hr = shell32.SHGetKnownFolderPath(
            ctypes.byref(folder_id), 0, None,
            ctypes.byref(found))
        if hr != 0 or not found.value:
            return None
        try:
            return found.value
        finally:
            # The shell hands the caller the string; freeing
            # it is the caller's job.
            ctypes.windll.ole32.CoTaskMemFree(
                ctypes.cast(found, ctypes.c_void_p))
    except Exception:
        return None


def _desktop_from_known_folder():
    """The desktop folder from the shell's Known Folder
    location (FOLDERID_Desktop), or None when it cannot be
    read."""
    return _known_folder_path(
        "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}")


def _public_desktop_from_known_folder():
    """The Public desktop folder from the shell's Known
    Folder location (FOLDERID_PublicDesktop), or None when
    it cannot be read."""
    return _known_folder_path(
        "{C4AA340D-F20F-4863-AFEF-F87EF2B9CD25}")


def _desktop_from_registry():
    """The desktop folder from the user's shell folders
    registry value, or None when it cannot be read.

    A second source for the same location, for when the
    shell call above is unavailable. The recorded value is a
    template holding entries such as %USERPROFILE%, so it is
    expanded before it is used. This is a platform seam,
    like _desktop_from_known_folder, and any failure returns
    None.
    """
    if sys.platform != "win32":
        return None
    try:
        import winreg
    except ImportError:
        return None
    key = None
    try:
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion"
            r"\Explorer\User Shell Folders")
        value, _kind = winreg.QueryValueEx(key, "Desktop")
    except OSError:
        return None
    finally:
        if key is not None:
            try:
                winreg.CloseKey(key)
            except OSError:
                pass
    if not isinstance(value, str) or not value:
        return None
    return os.path.expandvars(value) or None


def desktop_dir() -> Path:
    """The current user's desktop folder.

    On Windows the desktop is not always the folder named
    Desktop under the home folder: OneDrive folder backup, a
    common default, moves it, and so do some managed setups.
    So on Windows ask Windows where it is first: the shell's
    Known Folder location, then the registry value behind
    it, and only when neither answers fall back to the folder
    under the home folder. Off Windows the home folder
    answer is the one there is.

    A 2.0 install never touches the desktop. This is kept
    for the 1.x migration: putting the game's original
    shortcut back means knowing where the desktop is.
    """
    if sys.platform == "win32":
        for lookup in (_desktop_from_known_folder,
                       _desktop_from_registry):
            found = lookup()
            if found:
                return Path(found)
    return Path.home() / "Desktop"


def public_desktop_dir():
    """The Public desktop folder, or None when it cannot be
    found.

    Windows shows two desktop folders merged: the user's own
    and the Public one, which is where an installer running
    for every user puts its shortcuts. A game shortcut can
    sit in either, so the migration restore looks in both
    (see _find_game_shortcut). Off Windows there is no
    Public desktop and this answers None.
    """
    if sys.platform != "win32":
        return None
    found = _public_desktop_from_known_folder()
    if found:
        return Path(found)
    public = os.environ.get("PUBLIC")
    if public:
        return Path(public) / "Desktop"
    return None


# ---------- the game folder ----------

def _looks_like_syndicate(folder) -> bool:
    """Whether a folder holds a Syndicate install: the game
    program itself, or the dlc_14 forge the handler works
    on. A folder a launcher names is only offered as the
    game folder once this checks out, so the folder of some
    other game is never proposed by mistake."""
    folder = Path(folder)
    return (folder / "ACS.exe").is_file() \
        or (folder / DEFAULT_FORGE).is_file()


# ---------- config ----------

def config_path(base_dir) -> Path:
    return Path(base_dir) / CONFIG_NAME


def read_config(base_dir):
    """Return the recorded install as a dict, or None when there
    is no config. A config that cannot be read, or that records
    no game folder, is damaged and raises SetupError.

    Records written by every version are read: version 3 is
    the DLL install record, versions 1 and 2 are the 1.x
    shortcut wiring records, kept readable so migration and
    uninstall can undo what they set up."""
    path = config_path(base_dir)
    if not path.exists():
        return None
    try:
        # Read as bytes and decode, never through text mode:
        # text mode translates line endings on some systems,
        # and the values stored here (the internet shortcut's
        # original text in a 1.x record, above all) must come
        # back exactly.
        data = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, ValueError) as e:
        raise SetupError(
            f"the config file is damaged and cannot be read: {e}")
    if not isinstance(data, dict) or not data.get("game_dir"):
        raise SetupError(
            "the config file is damaged: it does not record a "
            "game folder")
    return data


def write_config(base_dir, config) -> None:
    base = Path(base_dir)
    base.mkdir(parents=True, exist_ok=True)
    path = config_path(base)
    tmp = path.with_name(path.name + ".tmp")
    if tmp.exists():
        clear_readonly(tmp)
    # newline="" stops text mode translating line endings on
    # write, so the file holds the same bytes on every system.
    # ensure_ascii is set explicitly, matching the cleanup
    # record (see write_cleanup_record in handler.py): both
    # files keep non-ASCII values as escapes and stay plain
    # ASCII on disk.
    tmp.write_text(json.dumps(config, indent=2,
                              ensure_ascii=True),
                   encoding="utf-8", newline="")
    # Replacing a read-only file fails on Windows (it works on
    # Linux, where only the folder's permissions matter), so
    # the flag comes off the old config first, the same as the
    # handler's writers do.
    if path.exists():
        clear_readonly(path)
    _replace_with_retry(tmp, path)


# ---------- the cleanup record in the data folder ----------

def _data_path(game_dir, data_dir) -> Path:
    """The handler data folder for this install."""
    return Path(data_dir) if data_dir else default_data_dir(game_dir)


# Record fields a 1.x install wrote for its shortcut wiring.
# A 2.0 record does not carry them: there is no wired
# shortcut and no launcher for the removal path to put back.
_LEGACY_RECORD_FIELDS = (
    "launcher", "desktop", "shortcut_kind", "shortcut_file",
    "shortcut_original_file", "shortcut_copy", "shortcut_text",
    "shortcut_target", "shortcut_arguments",
    "shortcut_working_dir", "shortcut_icon",
    "shortcut_description", "shortcut_sha256", "launch_url")


def _write_cleanup_record(game_dir, data_dir, config) -> Path:
    """Write the install half of the cleanup record.

    The record lives in the data folder so it survives the
    program folder being deleted, which is the whole point:
    when the handler program itself is gone, the dxgi.dll in
    the game folder reads this record and puts the forges
    back from it (per forge: the game file, the backup, and
    the vanilla and applied hashes). The forge list in it
    belongs to the handler, which rebuilds it from the
    journals on every journal write; whatever is already
    recorded here is carried through untouched. The
    bootstrap records the install itself (the game and data folders, the
    program folder, and the installed DLL with its hash),
    and drops the shortcut fields a 1.x record carried: a
    migrated install has no wired shortcut left to describe.
    """
    data_path = _data_path(game_dir, data_dir)
    record = read_cleanup_record(data_path) or {}
    record["version"] = CLEANUP_RECORD_VERSION
    record["game_dir"] = str(game_dir)
    record["data_dir"] = str(data_path)
    record["program_dir"] = config.get("program_dir")
    record["dll"] = config.get("dll")
    record["dll_sha256"] = config.get("dll_sha256")
    for field in _LEGACY_RECORD_FIELDS:
        record.pop(field, None)
    # A damaged record can hold a non-list "forges" value
    # (null, a dict, a string); setdefault would keep it
    # untouched and hand the DLL a record it must fail
    # whole. Anything that is not a list becomes an empty
    # list, which the handler rebuilds from the journals.
    if not isinstance(record.get("forges"), list):
        record["forges"] = []
    write_cleanup_record(data_path, record)
    # The bootstrap is running, so the program is here:
    # any absence
    # the DLL marked belongs to a stretch that has ended.
    clear_cleanup_absence(data_path)
    return data_path / CLEANUP_NAME


def ensure_cleanup_install_fields(game_dir, data_dir,
                                  config) -> bool:
    """Restore the cleanup record's install fields from the
    config, when they are missing.

    The handler rebuilds the record's forge list from the
    journals, but it never writes the install fields
    (program_dir, dll, dll_sha256): those belong to the
    install record. When a run died between the bootstrap's
    config write and its cleanup record write, or a damaged
    record was rebuilt without them, this puts them back
    through the same writer the bootstrap uses, which
    carries the record's forge list through untouched.
    Returns True when the record was rewritten.
    """
    data_path = _data_path(
        game_dir, data_dir or config.get("data_dir"))
    record = read_cleanup_record(data_path)
    if record is not None \
            and record.get("program_dir") \
            and record.get("dll") \
            and record.get("dll_sha256"):
        return False
    _write_cleanup_record(game_dir, str(data_path), config)
    return True


def restamp_for_moved_game(game_dir, data_dir=None,
                           base_dir=None) -> bool:
    """Restamp the records for a game folder that was moved.

    The game folder, the program folder, the data folder and
    the DLL can all be moved together (a library move in the
    store client does exactly that). The DLL then derives the
    new folder and the sync arrives with it named, but the
    config and the cleanup record still point at the old
    folder, and the cleanup record's forge entries name game
    files under the old folder, which the DLL's own record
    check rejects. When the program is in place in the named
    folder and the recorded game folder differs from it, this
    rewrites both records for the new folder before the sync
    runs: the config's game, program and DLL paths, with the
    DLL hash recomputed from the DLL in place, and the
    cleanup record rebuilt (its forge entries rebuilt from
    the journals, so every game file sits under the new
    folder, and its install fields taken from the restamped
    config). No migration runs and no DLL check is bypassed:
    the DLL in place must carry ForgeHand's marker or match
    the recorded hash, and anything else stops with the
    foreign DLL message. Returns True when a restamp was
    done, False when there was nothing to restamp.
    """
    base = Path(base_dir) if base_dir else program_dir()
    game_dir = Path(game_dir)
    try:
        config = read_config(base)
    except SetupError:
        return False
    if config is None \
            or config.get("version") in LEGACY_CONFIG_VERSIONS:
        return False
    if _same_recorded_path(config.get("game_dir"),
                           str(game_dir)):
        return False
    if not _program_in_place(base, game_dir):
        return False
    dll_path = game_dir / DLL_NAME
    recorded_hash = config.get("dll_sha256")
    if not dll_path.is_file() \
            or (not _dll_is_forgehand(dll_path)
                and not (recorded_hash
                         and sha256_file(dll_path)
                         == recorded_hash)):
        raise SetupError(_foreign_dll_message(dll_path))
    installed = game_dir / PROGRAM_FOLDER_NAME
    new_config = dict(config)
    new_config["game_dir"] = str(game_dir)
    new_config["program_dir"] = str(installed)
    new_config["dll"] = str(dll_path)
    new_config["dll_sha256"] = sha256_file(dll_path)
    write_config(base, new_config)
    if not _same_recorded_path(str(installed), str(base)):
        write_config(installed, new_config)
    data_path = _data_path(
        game_dir, data_dir or config.get("data_dir"))
    # The forge list is rebuilt from the journals below, so
    # the old folder's entries are cleared first: carrying
    # them through would leave game files under the old
    # folder in the record for any forge whose journal is
    # gone or damaged.
    existing = read_cleanup_record(data_path)
    if existing is not None:
        existing["forges"] = []
        write_cleanup_record(data_path, existing)
    _write_cleanup_record(game_dir, str(data_path), new_config)
    Handler(game_dir, DEFAULT_FORGE,
            data_path)._refresh_cleanup_record()
    return True


# ---------- reading and editing shortcuts (the platform seam) ----------
#
# A 2.0 install never reads or changes a shortcut. These
# seams are kept for one job: the 1.x migration, which has
# to read the kept copy of the game's original shortcut and
# recognize the wired shortcut a 1.x install left behind.

def _vbs_string(text: str) -> str:
    """Quote a string for a VBScript script: wrap it in double
    quotes and double any double quotes inside it."""
    return '"' + text.replace('"', '""') + '"'


def _decode_console_output(raw: bytes) -> str:
    """Decode what cscript printed.

    The script host writes its output in the console code
    page, while subprocess text mode would decode it with the
    locale encoding. The two disagree often enough that a
    shortcut property holding a character outside the locale
    set would come back garbled, and read_shortcut would
    record the garbled text as the shortcut's original, which
    a later restore would write into the user's real shortcut.
    Decoding the captured bytes directly, with the Windows
    ANSI codec on Windows, matches what the console wrote.
    """
    codec = "mbcs" if sys.platform == "win32" else "utf-8"
    return raw.decode(codec, errors="replace")


def _run_vbs(lines) -> str:
    """Run a small VBScript through cscript and return what it
    printed. No extra programs or libraries are needed, and it
    works the same from the frozen standalone program, which
    starts the script as a separate process with no window."""
    fd, tmp_name = tempfile.mkstemp(prefix="forgehand-shortcut-",
                                    suffix=".vbs")
    try:
        # UTF-16 with a byte order mark, the one encoding the
        # Windows script host reads correctly whatever the
        # system code page is; a path with characters outside
        # that code page would otherwise be garbled.
        # newline="" is load bearing here: the text already
        # carries \r\n line endings, and text mode on Windows
        # would translate each \n again and write \r\r\n.
        with os.fdopen(fd, "w", encoding="utf-16",
                       newline="") as f:
            f.write("\r\n".join(lines) + "\r\n")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        # The output is captured as bytes and decoded by
        # _decode_console_output: text mode would decode it
        # with the wrong encoding (see there). Standard input
        # is closed off rather than inherited: the script never
        # reads it, and an inherited handle that is missing or
        # invalid can stop the child from starting at all on
        # Windows.
        proc = subprocess.run(["cscript", "//nologo", tmp_name],
                              stdin=subprocess.DEVNULL,
                              capture_output=True,
                              creationflags=flags)
    finally:
        Path(tmp_name).unlink(missing_ok=True)
    if proc.returncode != 0:
        detail = (_decode_console_output(proc.stderr)
                  or _decode_console_output(proc.stdout)).strip()
        raise SetupError(
            "Windows could not work with the shortcut "
            f"({detail or 'no reason was given'})")
    return _decode_console_output(proc.stdout)


_SHORTCUT_FIELDS = ("target", "arguments", "working_dir",
                    "icon_location", "description")
_FIELD_TO_PROP = {"target": "TargetPath",
                  "arguments": "Arguments",
                  "working_dir": "WorkingDirectory",
                  "icon_location": "IconLocation",
                  "description": "Description"}


def read_shortcut(link_path):
    """Read the properties of a Windows .lnk shortcut as a dict
    with the keys in _SHORTCUT_FIELDS.

    This is a platform seam: the rest of setup works the same
    everywhere, and the tests replace this function with a
    stand-in because the real one only works on Windows.
    """
    if sys.platform != "win32":
        raise SetupError("shortcuts can only be read on Windows")
    lines = [
        'Set shell = CreateObject("WScript.Shell")',
        f"Set link = shell.CreateShortcut("
        f"{_vbs_string(str(link_path))})",
    ]
    for field in _SHORTCUT_FIELDS:
        lines.append(
            f'WScript.Echo "{field}=" & '
            f"link.{_FIELD_TO_PROP[field]}")
    out = _run_vbs(lines)
    props = {}
    for line in out.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() in _SHORTCUT_FIELDS:
            props[key.strip()] = value
    for field in _SHORTCUT_FIELDS:
        props.setdefault(field, "")
    return props


def update_shortcut(link_path, target=None, arguments=None,
                    working_dir=None, icon_location=None,
                    description=None):
    """Create or update a Windows .lnk shortcut. Only the fields
    passed are changed; a field left as None keeps the value the
    shortcut already has.

    This is a platform seam, like read_shortcut. A 2.0 install
    never calls it; it is kept for the property based shortcut
    restore the 1.x migration falls back to when the kept byte
    for byte copy is gone.
    """
    if sys.platform != "win32":
        raise SetupError(
            "shortcuts can only be changed on Windows")
    values = {"target": target, "arguments": arguments,
              "working_dir": working_dir,
              "icon_location": icon_location,
              "description": description}
    lines = [
        'Set shell = CreateObject("WScript.Shell")',
        f"Set link = shell.CreateShortcut("
        f"{_vbs_string(str(link_path))})",
    ]
    for field in _SHORTCUT_FIELDS:
        if values[field] is not None:
            lines.append(
                f"link.{_FIELD_TO_PROP[field]} = "
                f"{_vbs_string(values[field])}")
    lines.append("link.Save")
    _run_vbs(lines)
    if not Path(link_path).exists():
        raise SetupError(
            "Windows reported no error, but the shortcut file "
            "is not there")


def read_url_shortcut(path):
    """Read an internet shortcut (.url file). These are plain
    text, so no platform seam is needed. Returns the text
    plus the values setup needs from it (the address and the
    icon). The text is decoded for parsing only, and bytes it
    cannot read are replaced: an internet shortcut stored in
    the system ANSI code page loses those bytes in the text,
    which is why the migration restore works from the byte
    for byte copy a 1.x setup kept, never from this text (see
    _restore_shortcut). The file is read as bytes so its
    line endings survive the round trip exactly."""
    text = Path(path).read_bytes().decode("utf-8",
                                          errors="replace")
    found = {"text": text, "url": "", "icon_file": "",
             "icon_index": "0"}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip().lower()
        if key == "url":
            found["url"] = value.strip()
        elif key == "iconfile":
            found["icon_file"] = value.strip()
        elif key == "iconindex":
            found["icon_index"] = value.strip()
    return found


# ---------- the 1.x launcher file ----------

def _has_launcher_marker(path) -> bool:
    """Whether a file is a launcher a 1.x setup wrote. The
    marker is looked for as raw bytes in both encodings the
    launcher was written in: UTF-16 (later) and UTF-8
    (earlier)."""
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return False
    return (LAUNCHER_MARKER.encode("utf-16-le") in raw
            or LAUNCHER_MARKER.encode("utf-8") in raw)


def _remove_launcher(path) -> bool:
    """Remove the launcher if it is still the file a 1.x setup
    wrote (it carries the marker). Returns True when removed.
    A file with the launcher's name but no marker is not
    ForgeHand's and is left alone."""
    path = Path(path)
    if not path.exists():
        return False
    if not _has_launcher_marker(path):
        return False
    clear_readonly(path)
    path.unlink()
    return True


# ---------- putting the game's shortcut back (1.x migration) ----------

def _notify_shell_of_change(removed=None, added=None):
    """Tell the Windows shell that shortcut files on the
    desktop were removed and added, so Explorer redraws the
    desktop from the files that are really there.

    This is a platform seam, like read_shortcut. Restoring an
    internet shortcut swaps one file for another with the
    same display name (the wired .lnk is deleted, the .url
    takes its place), and Explorer does not always notice the
    swap on its own: it can keep drawing the removed file's
    icon next to the new one, so the desktop shows two icons
    for the game while only one shortcut file exists. The
    shell is told three things: the removed file as a delete,
    the added file as a create, and the folder holding them as
    changed (SHCNE_UPDATEDIR), which is the notice that makes
    Explorer reread a folder's contents.

    The return value is a short status the caller can keep:
    "sent" when the shell was told, "not on Windows" off
    Windows, and "failed: <reason>" when the call could not
    be made. A failure is reported, never raised, because a
    desktop that redraws late is a display fault, never a
    reason to fail a restore that already succeeded."""
    if sys.platform != "win32":
        return "not on Windows"
    try:
        import ctypes

        shell32 = ctypes.windll.shell32
        # The item named as a wide character path
        # (SHCNF_PATHW) in each notice.
        for event, path in ((0x00000002, removed),
                            (0x00000001, added)):
            if path is not None:
                shell32.SHChangeNotify(
                    event, 0x0005, ctypes.c_wchar_p(str(path)),
                    None)
        folders = []
        for path in (removed, added):
            if path is not None:
                folder = str(Path(path).parent)
                if folder not in folders:
                    folders.append(folder)
        for folder in folders:
            # SHCNE_UPDATEDIR: the folder's contents changed.
            shell32.SHChangeNotify(
                0x00001000, 0x0005,
                ctypes.c_wchar_p(folder), None)
        return "sent"
    except Exception as exc:
        return f"failed: {exc}"


def _find_game_shortcut(desktop):
    """The game's own desktop shortcut, as a Path, or None.
    Ubisoft Connect and Epic both name it after the game; it
    can be a .lnk file or an internet shortcut (.url). The
    user's own desktop is searched first, then the Public
    desktop: an installer that ran for every user puts the
    shortcut there, and Windows shows the two merged, so a
    shortcut the user can see on their desktop can live in
    either folder. Kept for the 1.x migration, which has to
    find the wired shortcut to put the original back."""
    places = [Path(desktop)]
    public = public_desktop_dir()
    if public is not None and public != Path(desktop):
        places.append(public)
    for place in places:
        for suffix in (".lnk", ".url"):
            candidate = place / (GAME_SHORTCUT_STEM + suffix)
            if candidate.exists():
                return candidate
    return None


def _shortcut_folder(record, desktop):
    """The folder the recorded shortcut file is in: the
    desktop setup was given, or the Public desktop when the
    file is there instead (a 1.x setup wired a shortcut found
    on either, and the restore has to work on the one that is
    actually there). Falls back to the given desktop when
    the file is in neither."""
    name = record.get("file")
    if name:
        for folder in (Path(desktop), public_desktop_dir()):
            if folder is not None and (folder / name).exists():
                return folder
    return Path(desktop)


def _restore_shortcut(record, desktop, notes, copy_path=None):
    """Put the game's shortcut back the way a 1.x setup found
    it, from the recorded properties (a .lnk) or the recorded
    text (an internet shortcut).

    This is the fallback restore, used when the byte for byte
    copy a 1.x setup kept is gone: for an internet shortcut
    the kept copy is preferred whenever the caller can name
    it and it is still there, because the recorded text went
    through a decode that replaces bytes it cannot read (see
    read_url_shortcut), so a shortcut stored in the system
    ANSI code page would come back damaged if it were rebuilt
    from the text. The text is exact for the UTF-8 files the
    launchers themselves write.
    """
    if not record:
        return
    desktop = _shortcut_folder(record, desktop)
    link_path = Path(desktop) / record["file"]
    if record.get("kind") == "url":
        # Only ever delete the file setup itself made: the
        # recorded name, in the desktop folder.
        if link_path.exists() and link_path.parent == Path(desktop):
            clear_readonly(link_path)
            link_path.unlink()
        original_path = Path(desktop) / record["original_file"]
        if original_path.exists():
            notes.append(
                "the game's original shortcut file is back on "
                "the desktop already, so it was left as it is")
        elif copy_path is not None and Path(copy_path).is_file():
            original_path.write_bytes(
                Path(copy_path).read_bytes())
        else:
            original_path.write_bytes(
                record["original_text"].encode("utf-8"))
        _notify_shell_of_change(removed=link_path,
                                added=original_path)
        return
    if not link_path.exists():
        notes.append(
            "the game's shortcut is not on the desktop anymore, "
            "so there was nothing to put back")
        return
    original = record["original"]
    update_shortcut(link_path, target=original.get("target", ""),
                    arguments=original.get("arguments", ""),
                    working_dir=original.get("working_dir", ""))


def _shortcut_still_wired(shortcut_path) -> bool:
    """Whether the shortcut at this path currently points at
    the 1.x launcher.

    An internet shortcut is the original form, never the
    wired one: wiring replaced it with a .lnk. A .lnk counts
    as wired when its target is wscript.exe and its arguments
    name the launcher, the same test the 1.x launcher's own
    removal used. A shortcut that cannot be read counts as
    wired: the migration leaves a shortcut it cannot inspect
    alone rather than guess at it.
    """
    if Path(shortcut_path).suffix.lower() != ".lnk":
        return False
    try:
        props = read_shortcut(shortcut_path)
    except SetupError:
        return True
    return props.get("target", "").lower().endswith(
        "wscript.exe") and LAUNCHER_NAME.lower() in props.get(
            "arguments", "").lower()


def _remove_old_shortcut(base, desktop, config):
    """Remove the desktop shortcut a version 1.0 setup created,
    when it is still there. Only that fixed file name, in the
    desktop folder, is ever deleted."""
    recorded = config.get("shortcut")
    if not isinstance(recorded, str):
        return
    link_path = Path(recorded)
    if link_path.name == OLD_SHORTCUT_FILE \
            and link_path.parent == Path(desktop) \
            and link_path.exists():
        # A read-only file cannot be unlinked on Windows.
        clear_readonly(link_path)
        link_path.unlink()


# ---------- path comparisons ----------

def _same_recorded_path(recorded, current) -> bool:
    """Whether a path written into the config and a path given
    now name the same folder.

    The comparison first puts both paths in their
    canonical form, so two spellings of one folder (a short
    8.3 name and its long form, or a path through a link)
    match: the program's own location comes back resolved,
    while a folder named on a command line can arrive in
    whatever spelling the caller had, and a spelling
    difference must not read as a different folder. It then
    normalizes the slash direction and drops a trailing
    slash. On Windows it also folds letter case: folders
    there are not case sensitive, and a game path the user
    types in a different case than the one the record
    holds is the same folder, not a different install. Off
    Windows, case stays significant, as it is on those
    filesystems.
    """
    if recorded is None or current is None:
        return recorded is None and current is None
    def norm(value):
        text = str(value)
        try:
            text = str(Path(text).resolve())
        except Exception:
            pass
        out = text.replace("\\", "/").rstrip("/")
        if sys.platform == "win32":
            out = out.casefold()
        return out
    return norm(recorded) == norm(current)


def _permission_message(error) -> str:
    """A plain words explanation for a write Windows refused,
    instead of the raw system error: what ForgeHand needs to
    write, and the likely cause a user can act on."""
    where = ""
    if getattr(error, "filename", None):
        where = f" (the file was {error.filename})"
    return (
        "ForgeHand was not allowed to write a file it needs"
        f"{where}. ForgeHand needs to write into the game "
        "folder: its record next to the program, and its "
        "data folder (ForgeHandData) inside the game folder. "
        "The game folder looks read only for your account, "
        "or protected by Windows. Check the game folder's "
        "permissions, or install the game somewhere your "
        "account can write to, then launch the game again")


# ---------- the program folder and dxgi.dll ----------

def _program_in_place(base, game_dir) -> bool:
    """Whether the program is running from the folder
    inside the game folder (the Vortex deploy case, or a
    user running the installed copy by hand). The files are
    then verified in place instead of copied."""
    return _same_recorded_path(
        str(base), str(Path(game_dir) / PROGRAM_FOLDER_NAME))


def _recorded_dll_hash(game_dir, data_dir, base):
    """The SHA-256 of the dxgi.dll a previous install
    recorded, from wherever a record of it survives: the
    config next to the program, the config in the
    installed program folder, or the cleanup record in the
    data folder. None when no record names one. This hash is
    what tells ForgeHand's DLL apart from a foreign one."""
    candidates = []
    try:
        config = read_config(base)
    except SetupError:
        config = None
    if config:
        candidates.append(config.get("dll_sha256"))
    installed = Path(game_dir) / PROGRAM_FOLDER_NAME
    if not _same_recorded_path(str(installed), str(base)):
        try:
            config = read_config(installed)
        except SetupError:
            config = None
        if config:
            candidates.append(config.get("dll_sha256"))
    record = read_cleanup_record(_data_path(game_dir, data_dir))
    if record:
        candidates.append(record.get("dll_sha256"))
    for value in candidates:
        if value:
            return value
    return None


def _dll_is_forgehand(path) -> bool:
    """Whether the file at this path is ForgeHand's dxgi.dll,
    by the marker byte string the DLL binary carries. A file
    that cannot be read is not ForgeHand's."""
    try:
        return DLL_MARKER in Path(path).read_bytes()
    except OSError:
        return False


def _foreign_dll_message(dest) -> str:
    return (
        f"another {DLL_NAME} is already in the game folder "
        f"({dest}), and ForgeHand will not replace it: it is "
        "not ForgeHand's DLL. If that file is a mod or a "
        "tool you use, ForgeHand cannot work alongside it. "
        "Move or remove it yourself if you want ForgeHand "
        "installed. Nothing was changed")


def _remove_our_dll(dll_path, recorded_hash):
    """Remove a dxgi.dll, but only when it is ForgeHand's.

    Returns "removed", "absent", or a plain words reason the
    DLL was left in place. A DLL carrying ForgeHand's marker
    is ForgeHand's whatever hash it has: a newer ForgeHand
    DLL swapped in by an upgrade or a redeploy no longer
    matches the recorded hash, and refusing it would make
    uninstall a dead end for ForgeHand's own file. The
    refusal is kept for a file with neither the marker nor
    the recorded hash: that one may be a foreign file that
    took the DLL's place, and it is not ForgeHand's to
    delete."""
    dll_path = Path(dll_path)
    if not dll_path.exists():
        return "absent"
    if _dll_is_forgehand(dll_path):
        clear_readonly(dll_path)
        dll_path.unlink()
        return "removed"
    if not recorded_hash:
        return (f"the {DLL_NAME} in the game folder was left "
                "in place: no install record names its hash, so "
                "ForgeHand cannot tell that it is its own")
    if sha256_file(dll_path) != recorded_hash:
        return (f"the {DLL_NAME} in the game folder was left "
                "in place: it does not match the DLL the "
                "install record names, so it may not be "
                "ForgeHand's")
    clear_readonly(dll_path)
    dll_path.unlink()
    return "removed"


def _remove_disabled_dll(game_dir):
    """Remove a dxgi.dll.forgehand-disabled file, the name the
    DLL renames itself to when it disables itself at the
    second removal stage. The file is ForgeHand's own DLL
    under a name nothing loads, so it is inert leftover;
    the bootstrap and the undo paths may delete it,
    but only when
    the DLL marker says the file is ForgeHand's, the same
    positive identification every other DLL route uses: a
    same named file without the marker is not ForgeHand's
    to delete, and is left in place. Returns True when a
    file was removed, or the plain words reason it was left
    in place when one was found but is not ForgeHand's."""
    path = Path(game_dir) / DISABLED_DLL_NAME
    if not path.exists():
        return False
    if not _dll_is_forgehand(path):
        return (f"a {DISABLED_DLL_NAME} file is in the game "
                "folder, but it does not carry ForgeHand's "
                "marker, so it was left in place: it may not "
                "be ForgeHand's file")
    clear_readonly(path)
    path.unlink()
    return True


# ---------- the 1.x migration: undoing the shortcut wiring ----------

def _legacy_shortcut_record(config, data_path):
    """The (shortcut record, kept copy path) a 1.x install
    left behind, or (None, None).

    The config next to the program is the first source. When
    it is gone (the old program folder was deleted) the
    cleanup record in the data folder carries the same facts
    in flattened fields, and the record is rebuilt from them:
    for a .lnk the original properties are read back from the
    kept copy when it is there, and taken from the recorded
    fields when it is not.
    """
    if config is not None:
        record = config.get("shortcut")
        if isinstance(record, dict):
            return record, config.get("shortcut_copy")
    existing = read_cleanup_record(data_path)
    if not existing:
        return None, None
    kind = existing.get("shortcut_kind")
    file_name = existing.get("shortcut_file")
    original_file = existing.get("shortcut_original_file")
    copy = existing.get("shortcut_copy")
    if not file_name or not original_file:
        return None, copy
    if kind == "url":
        record = {"file": file_name, "kind": "url",
                  "original_file": original_file,
                  "original_text": existing.get(
                      "shortcut_text") or "",
                  "original_url": existing.get("launch_url")
                  or GAME_LAUNCH_URL}
        return record, copy
    if kind == "lnk":
        original = None
        if copy and Path(copy).is_file():
            try:
                original = read_shortcut(copy)
            except SetupError:
                original = None
        if original is None:
            original = {
                "target": existing.get("shortcut_target", ""),
                "arguments": existing.get(
                    "shortcut_arguments", ""),
                "working_dir": existing.get(
                    "shortcut_working_dir", ""),
                "icon_location": existing.get(
                    "shortcut_icon", ""),
                "description": existing.get(
                    "shortcut_description", "")}
        record = {"file": file_name, "kind": "lnk",
                  "original": original}
        return record, copy
    return None, copy


def _write_verified_copy(copy, dest) -> None:
    """Write the kept copy's bytes to dest through a temp
    file beside it, hash checked before the replace, so a
    failed write leaves dest exactly as it was. Raises
    SetupError when the copy that lands does not match the
    kept copy."""
    tmp = dest.with_name(dest.name + ".forgehand-new")
    if tmp.exists():
        clear_readonly(tmp)
    tmp.write_bytes(Path(copy).read_bytes())
    if sha256_file(tmp) != sha256_file(copy):
        tmp.unlink(missing_ok=True)
        raise SetupError(
            "the game's shortcut could not be put back: "
            "the restored file does not match the kept copy")
    if dest.exists():
        clear_readonly(dest)
    os.replace(tmp, dest)


def _restore_original_shortcut(record, desktop, copy_path):
    """Put the game's original shortcut back byte for byte
    from the kept copy a 1.x setup made, and check the result
    by hash.

    Returns a short note when something was done or a file
    was deliberately left alone, and None when there was
    nothing to do. Raises SetupError when the shortcut is
    still wired and cannot be put back: the migration must
    stop there rather than leave an install half undone.

    A shortcut the user has already replaced with something
    of their own is left alone: it is not ForgeHand's wiring
    anymore, and overwriting it would trade one problem for
    another.
    """
    folder = _shortcut_folder(record, desktop)
    wired_path = Path(folder) / record["file"]
    original_name = record.get("original_file") \
        or record["file"]
    original_path = Path(folder) / original_name
    copy = Path(copy_path) if copy_path else None
    copy_ok = copy is not None and copy.is_file()
    if record.get("kind") == "url":
        if wired_path.exists():
            if not _shortcut_still_wired(wired_path):
                return ("the shortcut now on the desktop is "
                        "not the one ForgeHand wired, so it "
                        "was left as it is")
            if not copy_ok:
                raise SetupError(
                    "the game's shortcut still points at "
                    "ForgeHand, but the kept copy of the "
                    f"original shortcut ({copy_path}) is "
                    "missing, so it cannot be put back; "
                    "nothing was changed. Put the shortcut "
                    "back by hand, or find the kept copy, and "
                    "launch the game again")
            if original_path.exists() \
                    and sha256_file(original_path) \
                    != sha256_file(copy):
                # A file is already back at the original's
                # place, and it is not the kept copy: it is
                # the user's own, so it stays. The wired file
                # is ForgeHand's and still goes.
                clear_readonly(wired_path)
                wired_path.unlink()
                _notify_shell_of_change(removed=wired_path)
                return ("the game's original shortcut file "
                        "was already back on the desktop, so "
                        "it was left as it is and the wired "
                        "shortcut was removed")
            # The original is written and hash checked
            # before the wired file is deleted, so a failed
            # write leaves the desktop exactly as it was.
            _write_verified_copy(copy, original_path)
            clear_readonly(wired_path)
            wired_path.unlink()
            _notify_shell_of_change(removed=wired_path,
                                    added=original_path)
            return "the game's shortcut was put back the way it was"
        if not original_path.exists() and copy_ok:
            _write_verified_copy(copy, original_path)
            _notify_shell_of_change(added=original_path)
            return "the game's shortcut was put back the way it was"
        return None
    # a .lnk shortcut: the wired file and the original share
    # one name, so the restore replaces the wired file, but
    # only with a copy that was written beside it and hash
    # checked first (see _write_verified_copy)
    if not wired_path.exists():
        return None
    if copy_ok and sha256_file(wired_path) == sha256_file(copy):
        return None
    if not _shortcut_still_wired(wired_path):
        return ("the shortcut now on the desktop is not the "
                "one ForgeHand wired, so it was left as it is")
    if copy_ok:
        _write_verified_copy(copy, wired_path)
        return "the game's shortcut was put back the way it was"
    raise SetupError(
        "the game's shortcut still points at ForgeHand, but "
        "the kept copy of the original shortcut "
        f"({copy_path}) is missing, so it cannot be put "
        "back; nothing was changed. Put the shortcut back by "
        "hand, or find the kept copy, and launch the game again")


def _legacy_install_present(game_dir, data_path, config) -> bool:
    """Whether a 1.x install is in place to migrate: a version
    1 or 2 config record, the launcher file in the game
    folder, or a cleanup record carrying shortcut fields."""
    if config is not None \
            and config.get("version") in LEGACY_CONFIG_VERSIONS:
        return True
    if (Path(game_dir) / LAUNCHER_NAME).exists():
        return True
    existing = read_cleanup_record(data_path)
    if existing and existing.get("shortcut_file"):
        return True
    return False


def _undo_legacy_wiring(game_dir, data_dir, base, desktop,
                        config):
    """Undo a 1.x install's wiring completely: the version
    1.0 desktop shortcut removed, the game's original
    shortcut put back byte for byte from the kept copy, and
    the launcher file deleted. Returns the list of things
    done, in plain words. Raises SetupError when the
    shortcut cannot be put back, before anything else in the
    caller proceeds."""
    done = []
    data_path = _data_path(game_dir, data_dir)
    # The game's shortcut goes back first, before anything
    # is deleted: if the restore cannot be done it raises
    # here, and the install is exactly as it was, nothing
    # half undone.
    record, copy_path = _legacy_shortcut_record(config,
                                                data_path)
    if record is not None:
        note = _restore_original_shortcut(record, desktop,
                                          copy_path)
        if note:
            done.append(note)
    if config is not None \
            and config.get("version") == 1:
        before = config.get("shortcut")
        _remove_old_shortcut(base, desktop, config)
        if isinstance(before, str) \
                and not Path(before).exists():
            done.append("the desktop shortcut version 1.0 "
                        "created")
    launcher = Path(game_dir) / LAUNCHER_NAME
    if launcher.exists() and _remove_launcher(launcher):
        done.append("the launcher file in the game folder")
    return done


# ---------- bootstrap: the first launch record ----------

def bootstrap_install(game_dir, forge_relpath=DEFAULT_FORGE,
                      data_dir=None, base_dir=None,
                      desktop=None) -> SetupResult:
    """Record the install on the first launch, from the
    program's own location. Internal: cli.py runs this when
    a command arrives and no install record exists yet. It
    copies nothing and installs nothing; the dxgi.dll and
    the forgehand folder are already in the game folder,
    placed there by hand or by a Vortex deploy, and this
    only writes the record for them. Refusals come back as
    a SetupResult that is not ok, with a plain words
    message. The game folder is recorded in its canonical
    form, so the record names the same folder no matter
    what spelling the caller used for it."""
    try:
        return _bootstrap_install(
            Path(game_dir).resolve(), forge_relpath,
            Path(data_dir) if data_dir else None,
            Path(base_dir) if base_dir else program_dir(),
            Path(desktop) if desktop else None)
    except PermissionError as e:
        return SetupResult(False, _permission_message(e))
    except Exception as e:
        return SetupResult(False, str(e) or e.__class__.__name__)


def _bootstrap_install(game_dir, forge_relpath, data_dir, base,
                       desktop):
    if not game_dir.is_dir():
        raise SetupError(f"the game folder is not there: {game_dir}")
    if not _looks_like_syndicate(game_dir):
        raise SetupError(
            f"that folder does not look like a Syndicate "
            f"install: {game_dir}; it holds neither the game "
            "program (ACS.exe) nor the game forge ForgeHand "
            "works on. Nothing was changed")
    forge_path = game_dir / Path(forge_relpath)
    if not forge_path.is_file():
        raise SetupError(
            f"the game forge is not in that folder: {forge_path}; "
            "ForgeHand only works on a Syndicate install")
    if not _program_in_place(base, game_dir):
        raise SetupError(
            "ForgeHand is not in place: the program has to "
            "live in the forgehand folder inside the game "
            f"folder ({Path(game_dir) / PROGRAM_FOLDER_NAME}), "
            f"but it is running from {base}. Put the "
            "forgehand folder in the game folder and launch "
            "the game again")
    dest_dll = game_dir / DLL_NAME
    if not dest_dll.is_file():
        raise SetupError(
            f"there is no {DLL_NAME} in the game folder "
            f"({dest_dll}). Put the {DLL_NAME} from the "
            "ForgeHand release in the game folder, next to "
            "the forgehand folder, and launch the game again. "
            "Nothing was changed")
    recorded_hash = _recorded_dll_hash(game_dir, data_dir, base)
    if not _dll_is_forgehand(dest_dll) and not (
            recorded_hash
            and sha256_file(dest_dll) == recorded_hash):
        raise SetupError(_foreign_dll_message(dest_dll))
    existing = read_config(base)
    data_path = _data_path(game_dir, data_dir)
    notes = []
    # The 1.x migration runs before any record is written:
    # if the shortcut cannot be put back it raises here, and
    # the install is exactly as it was, nothing half migrated
    # and no record written for an install that did not
    # finish readying itself.
    migrated = _legacy_install_present(game_dir, data_path,
                                       existing)
    if migrated:
        # The desktop folder is resolved only here, where a
        # legacy install is actually present and its wiring
        # is about to be undone: on Windows that lookup asks
        # the shell and the registry, and a clean install
        # must not touch it at all.
        if desktop is None:
            desktop = desktop_dir()
        done = _undo_legacy_wiring(game_dir, data_dir, base,
                                   desktop, existing)
        notes.append(
            "the old shortcut wiring was removed ("
            + "; ".join(done) + ")" if done else
            "the old shortcut wiring was removed")
    disabled_outcome = _remove_disabled_dll(game_dir)
    if disabled_outcome is True:
        notes.append(f"a leftover {DISABLED_DLL_NAME} file "
                     "was removed")
    elif disabled_outcome:
        notes.append(disabled_outcome)
    # The data folder structure is made here, before the
    # sync runs, so a first time user never has to create a
    # folder: the data folder itself, the Mods folder the
    # docs point at, and the backup folder the handler puts
    # vanilla forges in.
    data_path.mkdir(parents=True, exist_ok=True)
    (data_path / "Mods").mkdir(parents=True, exist_ok=True)
    (data_path / "backup").mkdir(parents=True, exist_ok=True)
    dll_hash = sha256_file(dest_dll)
    installed = Path(game_dir) / PROGRAM_FOLDER_NAME
    config = {"version": CONFIG_VERSION,
              "game_dir": str(game_dir),
              "forge": forge_relpath,
              "data_dir": str(data_dir) if data_dir else None,
              "program_dir": str(installed),
              "dll": str(dest_dll),
              "dll_sha256": dll_hash,
              "sync_contract": SYNC_CONTRACT_VERSION}
    write_config(base, config)
    if not _same_recorded_path(str(installed), str(base)):
        write_config(installed, config)
    _write_cleanup_record(game_dir, data_dir, config)
    if migrated:
        # The migration just put the game's original shortcut
        # back, so claiming no shortcut was changed would not
        # be true for this run; what this install itself did
        # not do is wire one.
        shortcut_sentence = ("Nothing was added to your "
                             "desktop and no shortcut was "
                             "wired")
    else:
        shortcut_sentence = ("Nothing was added to your "
                             "desktop and no shortcut was "
                             "changed")
    message = (
        "ForgeHand is ready: the ForgeHand program is in "
        f"{installed} and {DLL_NAME} is in the game folder. "
        "Launch the game the way you always do, from wherever "
        "you launch it, and ForgeHand syncs your mods first; "
        "if a sync fails the game does not start and the "
        "reason is in the log in the ForgeHandData folder. "
        + shortcut_sentence)
    if notes:
        message += "; " + "; ".join(notes)
    return SetupResult(True, message, None)


# ---------- the removal undo ----------

def remove_setup(base_dir=None, desktop=None) -> SetupResult:
    try:
        return _remove_setup(
            Path(base_dir) if base_dir else program_dir(),
            Path(desktop) if desktop else desktop_dir())
    except Exception as e:
        return SetupResult(False, str(e) or e.__class__.__name__)


def _remove_setup(base, desktop):
    config = read_config(base)
    if config is None:
        return SetupResult(
            True, "ForgeHand is not installed; nothing to remove")
    removed = []
    notes = []
    game_dir = Path(config["game_dir"])
    data_dir = config.get("data_dir")
    data_path = _data_path(game_dir, data_dir)
    # Any 1.x wiring still present comes undone first, the
    # same undo the migration runs: a shortcut that cannot be
    # put back stops the removal before anything else goes.
    if _legacy_install_present(game_dir, data_path, config):
        done = _undo_legacy_wiring(game_dir, data_dir, base,
                                   desktop, config)
        removed.extend(done)
    recorded_hash = config.get("dll_sha256")
    if not recorded_hash:
        record = read_cleanup_record(data_path)
        if record:
            recorded_hash = record.get("dll_sha256")
    dll_value = config.get("dll")
    dll_path = Path(dll_value) if dll_value \
        else game_dir / DLL_NAME
    outcome = _remove_our_dll(dll_path, recorded_hash)
    dll_left = False
    if outcome == "removed":
        removed.append(f"the {DLL_NAME} file in the game folder")
    elif outcome != "absent":
        # The DLL stays, so the record stays with it: the
        # recorded DLL hash in the config (and the cleanup
        # record) is the only thing that can ever prove a
        # later removal is deleting ForgeHand's own file.
        # Deleting the record here would strand the DLL
        # permanently, unremovable by any later removal
        # or uninstall.
        dll_left = True
        notes.append(outcome + "; the install record was kept, "
                     "so the removal can be finished later: "
                     "deal with that file, then run uninstall "
                     "again")
    disabled_outcome = _remove_disabled_dll(game_dir)
    if disabled_outcome is True:
        removed.append(f"the leftover {DISABLED_DLL_NAME} file")
    elif disabled_outcome:
        notes.append(disabled_outcome)
    if not dll_left:
        # The copy of the record in the installed program
        # folder goes too, when it is a different file from
        # this one.
        program_dir_recorded = config.get("program_dir")
        if program_dir_recorded:
            other = config_path(program_dir_recorded)
            if not _same_recorded_path(str(other.parent),
                                       str(base)) \
                    and other.exists():
                clear_readonly(other)
                other.unlink(missing_ok=True)
        cfg = config_path(base)
        if cfg.exists():
            # A read-only file cannot be unlinked on Windows.
            clear_readonly(cfg)
        cfg.unlink(missing_ok=True)
        removed.append("the config file")
    parts = []
    if removed:
        parts.append("removed " + " and ".join(removed))
    if notes:
        parts.append("; ".join(notes))
    message = "; ".join(parts)
    message += ("; the game folder's forges and its "
                "ForgeHand data were not touched")
    return SetupResult(True, message)


# ---------- the rest of uninstall (used by cli.py) ----------

def _rmtree_onexc(func, path, exc) -> None:
    """shutil.rmtree error handler: clear the read-only flag
    on the path that failed and retry the operation once.

    On Windows a read-only file inside a tree makes the whole
    removal fail; every other deleter in this module clears
    the flag first, and a tree removal cannot know its files
    in advance, so the clearing happens here, at the failure.
    A retry that fails too raises its own error, which the
    caller in cli.py turns into a plain words message.
    """
    clear_readonly(path)
    func(path)


def _rmtree(path) -> None:
    shutil.rmtree(path, onexc=_rmtree_onexc)


def remove_install_state(game_dir, data_dir=None):
    """Delete ForgeHand's own files from the data folder:
    the journals, the backups, the log, the cleanup record,
    and the rest of its state. The user's payload files in
    the data folder's Mods folder are never deleted; they are
    not ForgeHand's. Returns a list of plain words notes."""
    data_path = _data_path(game_dir, data_dir)
    if not data_path.is_dir():
        return []
    for entry in sorted(data_path.iterdir()):
        if entry.name.casefold() == "mods":
            continue
        if entry.is_dir() and not entry.is_symlink():
            _rmtree(entry)
        else:
            clear_readonly(entry)
            entry.unlink()
    return ["ForgeHand's own files in the ForgeHandData "
            "folder were deleted; your mod payload files in "
            "its Mods folder were kept"]


def remove_game_program_folder(game_dir, running_base):
    """Remove the installed program folder from the game
    folder. Returns True when it was removed. When the
    running program itself lives in that folder it cannot be
    removed from under itself, so it is left and False comes
    back; the caller tells the user it can be deleted by
    hand."""
    target = Path(game_dir) / PROGRAM_FOLDER_NAME
    if _same_recorded_path(str(running_base), str(target)):
        return False
    if target.is_dir():
        _rmtree(target)
        return True
    return False
