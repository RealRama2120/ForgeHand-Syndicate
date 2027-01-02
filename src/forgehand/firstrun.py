"""First run setup: wire the game's own shortcut to ForgeHand.

Setup does three things:

- It writes a small config file next to the program recording
  the game folder (and the forge and data folder, when they were
  given), so later commands can find the game without --game.
- It writes a small launcher script, ForgeHandLaunch.vbs, into
  the game folder. The launcher runs the ForgeHand sync first
  when the ForgeHand program is installed, and starts the plain
  game when it is not.
- On Windows it points the game's existing desktop shortcut
  (same name, same icon) at that launcher. No new shortcut is
  created and nothing is added to the desktop.

Because the launcher falls back to the plain game when the
ForgeHand program is gone, deleting the ForgeHand program
folder is safe. The removal then runs in two stages, working
from a cleanup record kept in the ForgeHandData folder inside
the game folder (the program folder going away cannot take
the record with it). The launcher script itself carries a
second copy of that record, embedded when the launcher is
written and refreshed whenever the record changes, so the
removal can still finish when the data folder itself is what
was deleted: the shortcut goes back from the recorded
contents and the launcher deletes itself, and the forges are
put back whenever their backups are still there to work
from. At the first launch with the program
missing, every forge ForgeHand touched goes back to its hash
checked vanilla backup, and the launcher leaves a mark that
the program was missing; the record, the backups, the
shortcut wiring and the launcher itself all stay, so a Vortex
purge or an antivirus quarantine of the program file, both of
which look the same as a removal at that moment, costs
nothing but the restore. If the program comes back, the mark
is cleared and everything carries on as before. Only at a
second launch in a row with the program still missing does
the launcher finish the removal: the game's shortcut goes
back the way it was, ForgeHand's own files in the data folder
are deleted (the user's mod payload files in its Mods folder
are kept; they are not ForgeHand's to delete, and neither is
the vanilla backup of a forge whose game file no longer
matches what ForgeHand recorded, since that backup is the
only recorded copy of the original), the launcher
file itself is deleted last, and only then does the plain
game start. That one path covers both ways the program folder
goes away: deleted by hand, or removed by Vortex when the mod
is removed there. If any check fails during the removal, it
stops, leaves everything in place, and still starts the plain
game. Unsetup is the tidy route while the program is still
installed: it puts the shortcut back the way it was, removes
the launcher and the config file, and touches nothing else:
the game folder's mods, backups and journal stay as they are.

Running setup again with the same settings is fine. Running it
with different settings is refused until unsetup has been run.
Setup written by version 1.0 of ForgeHand, which created its
own desktop shortcut, is upgraded in place: the old shortcut is
removed and the wiring above is put in instead.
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

from .handler import (CLEANUP_NAME, DEFAULT_FORGE,
                      clear_cleanup_absence, clear_readonly,
                      default_data_dir, read_cleanup_record,
                      sha256_file, write_cleanup_record)

CONFIG_NAME = "forgehand.json"
CONFIG_VERSION = 2
GAME_SHORTCUT_STEM = "Assassin's Creed Syndicate"
LAUNCHER_NAME = "ForgeHandLaunch.vbs"
LAUNCHER_MARKER = "ForgeHand launcher"
GAME_LAUNCH_URL = "uplay://launch/1875/0"
# Setup keeps a byte for byte copy of the game's shortcut,
# under this name, in the data folder. The launcher's removal
# path copies it back, which restores the shortcut exactly
# without the script having to know how shortcuts work.
SHORTCUT_COPY_PREFIX = "shortcut-original"
# The version 1.0 setup created a shortcut with this name; the
# upgrade path and unsetup still know how to remove it.
OLD_SHORTCUT_FILE = "Assassin's Creed Syndicate (ForgeHand).lnk"


class SetupError(Exception):
    pass


@dataclass
class SetupResult:
    ok: bool
    message: str
    # the game shortcut setup pointed at ForgeHand, when there
    # was one on the desktop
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
    sit in either, so setup looks in both (see
    _find_game_shortcut). Off Windows there is no Public
    desktop and this answers None.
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


# ---------- finding the game folder ----------

# The Ubisoft Connect product number for Syndicate; its
# registry key under the launcher's installs holds the
# install folder.
UBISOFT_INSTALLS_KEY = (
    r"SOFTWARE\Ubisoft\Launcher\Installs\1875")


def _epic_manifest_dir():
    """The folder the Epic launcher keeps its install
    manifests in, or None when it cannot be named.

    A platform seam, like _desktop_from_registry: the tests
    stand in for the callers of this function, because the
    real folder only exists on a Windows machine with the
    Epic launcher on it."""
    if sys.platform != "win32":
        return None
    root = os.environ.get("ProgramData")
    if not root:
        return None
    return Path(root) / "Epic" / "EpicGamesLauncher" \
        / "Data" / "Manifests"


def _epic_install_candidates() -> list:
    """Install folders named by the Epic launcher's
    manifests, one per installed game.

    Every game the launcher manages has a manifest file
    holding its install location. Which of them is
    Syndicate is for the check in detect_game_folders to
    say; this only collects. A manifest that cannot be read
    is skipped. Platform seam: the tests replace this
    function with a stand-in.
    """
    folder = _epic_manifest_dir()
    if folder is None or not folder.is_dir():
        return []
    found = []
    for item in sorted(folder.glob("*.item")):
        try:
            data = json.loads(
                item.read_bytes().decode("utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            location = data.get("InstallLocation")
            if isinstance(location, str) and location:
                found.append(location)
    return found


def _ubisoft_install_candidates() -> list:
    """The install folder Ubisoft Connect recorded for
    Syndicate, from the registry, or an empty list.

    The launcher keeps one key per installed product; 1875
    is Syndicate. Both registry views are asked: the
    launcher has shipped as a 32 bit program, and on a
    64 bit system its key can sit in the WOW6432Node view
    instead of the native one. Platform seam, like
    _desktop_from_registry: any failure answers an empty
    list.
    """
    if sys.platform != "win32":
        return []
    try:
        import winreg
    except ImportError:
        return []
    found = []
    for access in (winreg.KEY_READ,
                   winreg.KEY_READ | winreg.KEY_WOW64_32KEY):
        key = None
        try:
            key = winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                UBISOFT_INSTALLS_KEY, 0, access)
            value, _kind = winreg.QueryValueEx(
                key, "InstallDir")
        except OSError:
            continue
        finally:
            if key is not None:
                try:
                    winreg.CloseKey(key)
                except OSError:
                    pass
        if isinstance(value, str) and value \
                and value not in found:
            found.append(value)
    return found


def _looks_like_syndicate(folder) -> bool:
    """Whether a folder holds a Syndicate install: the game
    program itself, or the dlc_14 forge the handler works
    on. A folder a launcher names is only offered as the
    game folder once this checks out, so the folder of some
    other game is never proposed by mistake."""
    folder = Path(folder)
    return (folder / "ACS.exe").is_file() \
        or (folder / DEFAULT_FORGE).is_file()


def detect_game_folders() -> list:
    """The verified Syndicate install folders on this
    computer, as Paths.

    Candidates come from the Epic launcher's manifests and
    from Ubisoft Connect's registry entry, in that order.
    Each one is verified before it is counted (see
    _looks_like_syndicate), and a folder two sources name is
    counted once. An empty list means neither source named
    a folder that checks out.
    """
    found = []
    for candidate in (_epic_install_candidates()
                      + _ubisoft_install_candidates()):
        if any(_same_recorded_path(str(folder), candidate)
               for folder in found):
            continue
        if _looks_like_syndicate(candidate):
            found.append(Path(candidate))
    return found


# ---------- config ----------

def config_path(base_dir) -> Path:
    return Path(base_dir) / CONFIG_NAME


def read_config(base_dir):
    """Return the recorded setup as a dict, or None when there
    is no config. A config that cannot be read, or that records
    no game folder, is damaged and raises SetupError."""
    path = config_path(base_dir)
    if not path.exists():
        return None
    try:
        # Read as bytes and decode, never through text mode:
        # text mode translates line endings on some systems,
        # and the values stored here (the internet shortcut's
        # original text above all) must come back exactly.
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
    # record (see write_cleanup_record in handler.py): that
    # record is read as system ANSI text by the launcher, and
    # the config holds the same paths and shortcut text, so
    # both files keep non-ASCII values as escapes and stay
    # plain ASCII on disk.
    tmp.write_text(json.dumps(config, indent=2,
                              ensure_ascii=True),
                   encoding="utf-8", newline="")
    # Replacing a read-only file fails on Windows (it works on
    # Linux, where only the folder's permissions matter), so
    # the flag comes off the old config first, the same as the
    # handler's writers do.
    if path.exists():
        clear_readonly(path)
    os.replace(tmp, path)


# ---------- the cleanup record in the data folder ----------

def _data_path(game_dir, data_dir) -> Path:
    """The handler data folder for this install."""
    return Path(data_dir) if data_dir else default_data_dir(game_dir)


def _write_cleanup_record(game_dir, data_dir, desktop,
                          config) -> Path:
    """Write setup's half of the cleanup record.

    The record lives in the data folder so it survives the
    program folder being deleted, which is the whole point:
    the launcher reads it on that launch and removes
    ForgeHand completely (see build_launcher_script). The
    forge list in it belongs to the handler, which rebuilds
    it from the journals on every journal write; whatever is
    already recorded here is carried through untouched.
    """
    data_path = _data_path(game_dir, data_dir)
    record = read_cleanup_record(data_path) or {}
    record["version"] = 1
    record["game_dir"] = str(game_dir)
    record["data_dir"] = str(data_path)
    record["launcher"] = str(Path(game_dir) / LAUNCHER_NAME)
    record["desktop"] = str(desktop)
    shortcut = config.get("shortcut") or {}
    record["shortcut_kind"] = shortcut.get("kind")
    record["shortcut_file"] = shortcut.get("file")
    record["shortcut_original_file"] = (
        shortcut.get("original_file") or shortcut.get("file"))
    record["shortcut_copy"] = config.get("shortcut_copy")
    # The shortcut's own contents, as the config holds them,
    # recorded alongside the kept copy's path. The copy is
    # the removal's first choice, but it lives in the data
    # folder: when the data folder itself is deleted, the
    # launcher's embedded copy of this record is all that is
    # left, and it can only put the shortcut back from what
    # is recorded here. An internet shortcut is recorded as
    # its text, with the kept copy's hash so the launcher can
    # check what it wrote; a .lnk shortcut is recorded as the
    # properties the restore sets on it.
    if shortcut.get("kind") == "url":
        record["shortcut_text"] = shortcut.get("original_text")
    elif shortcut.get("kind") == "lnk":
        original = shortcut.get("original") or {}
        record["shortcut_target"] = original.get("target", "")
        record["shortcut_arguments"] = original.get(
            "arguments", "")
        record["shortcut_working_dir"] = original.get(
            "working_dir", "")
        record["shortcut_icon"] = original.get(
            "icon_location", "")
        record["shortcut_description"] = original.get(
            "description", "")
    copy_path = config.get("shortcut_copy")
    if copy_path and Path(copy_path).is_file():
        record["shortcut_sha256"] = sha256_file(copy_path)
    record["launch_url"] = (shortcut.get("original_url")
                             or GAME_LAUNCH_URL)
    record.setdefault("forges", [])
    write_cleanup_record(data_path, record)
    # Setup is running, so the program is here: any absence
    # the launcher marked belongs to a stretch that has ended.
    clear_cleanup_absence(data_path)
    return data_path / CLEANUP_NAME


# ---------- reading and editing shortcuts (the platform seam) ----------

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
        # invalid (the program started by the launcher script,
        # whose host has no console of its own, for example)
        # can stop the child from starting at all on Windows.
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
    shortcut already has, which is how the game's shortcut keeps
    its own icon when setup points it at the launcher.

    This is a platform seam, like read_shortcut.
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
    which is why the restore works from the byte for byte
    copy setup keeps, never from this text (see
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


# ---------- the launcher in the game folder ----------

def _program_command():
    """How to run this program, as (target, argument prefix).

    Frozen: the executable itself, no prefix. From source: the
    Python interpreter running the forgehand package as a module.
    """
    exe = str(Path(sys.executable).resolve())
    if getattr(sys, "frozen", False):
        return exe, ""
    return exe, "-m forgehand"


def _program_probe():
    """What the launcher checks for before running the sync: a
    file (the frozen program) or a folder (the source package).
    Returns (path, is_folder)."""
    if getattr(sys, "frozen", False):
        return str(Path(sys.executable).resolve()), False
    return str(Path(__file__).resolve().parent), True


def _program_working_dir(base):
    if getattr(sys, "frozen", False):
        return str(base)
    # python -m forgehand finds the package when the working
    # folder is the src folder that holds it
    return str(Path(__file__).resolve().parents[1])


def _embedded_record_lines(record) -> list:
    """The lines of the launcher's EmbeddedCleanupRecord
    function: the cleanup record as a VBScript string,
    built up in pieces.

    The record travels as the same JSON text the scanner
    reads from the record file, written without line breaks
    (a script string cannot hold one) and in pieces of a
    few hundred characters (a script line has a length
    limit), with the quoting doubled, which is the script's
    own way of holding a quote inside a string. With no
    record to embed, the function returns an empty string
    and the removal has no fallback to work from.
    """
    if record is None:
        body = ""
    else:
        body = json.dumps(record, ensure_ascii=True)
    lines = ["",
             "Function EmbeddedCleanupRecord()",
             "    Dim text",
             '    text = ""']
    for at in range(0, len(body), 200):
        lines.append(
            f"    text = text & "
            f"{_vbs_string(body[at:at + 200])}")
    lines.append("    EmbeddedCleanupRecord = text")
    lines.append("End Function")
    return lines


def build_launcher_script(game_dir, base_dir, data_dir=None,
                          record=None) -> str:
    """The text of ForgeHandLaunch.vbs for this install.

    The script's one decision: if the ForgeHand program is
    there, run its launch command (sync, then start the game).
    If it is not, ForgeHand itself was removed: the program
    folder was deleted by hand, or Vortex removed the deployed
    files when the mod was removed there. The script then runs
    the removal the program can no longer run itself, working
    from the cleanup record in the data folder (see
    _write_cleanup_record), in two stages:

    - First launch with the program missing: every touched
      forge goes back to its vanilla backup, but only when the
      game file still holds the vanilla bytes or exactly the
      build the record names; a file that matches neither (the
      game was updated or repaired in the meantime) is left
      alone. Then the launcher leaves a mark in the data
      folder and stops: record, backups, shortcut wiring and
      launcher all stay, so if the absence was a Vortex purge
      or an antivirus quarantine rather than a removal, the
      program coming back simply clears the mark and carries
      on.
    - Second launch in a row with the program still missing:
      the game's shortcut goes back from the byte for byte
      copy setup kept, ForgeHand's own files in the data
      folder are deleted (the user's mod payload files in its
      Mods folder are kept; they are not ForgeHand's to
      delete), the script deletes itself last, and the plain
      game starts by the recorded launch route. The shortcut
      is only replaced when the file at the recorded place is
      still the wired shortcut setup made (its target is
      wscript.exe and its arguments name this launcher); a
      file that is something else is left alone and the
      removal note says so. If the recorded shortcut file is
      missing, the desktop is searched for a wired shortcut
      under another name (the user renamed it) and that one
      is removed instead, so no dead shortcut is left behind.
      A forge whose game file already holds the vanilla bytes
      counts as restored whatever state its backup is in, so
      a removal interrupted after the backups were deleted
      can still finish on a later launch. A game file that is
      missing altogether is put back from its hash checked
      backup through the same copy, verify and move sequence
      as a present one; the restore only reports success once
      the file is back and hashes to the recorded vanilla
      value. A forge that is skipped (its game file matches
      neither recorded hash) keeps its vanilla backup at the
      second stage instead of having it deleted with the rest
      of ForgeHand's files, and the removal note says the
      backup was kept and why. The shortcut restore works
      from the desktop folder as Windows reports it at
      removal time rather than the one recorded at setup,
      with the recorded folder as the fallback, so a desktop
      that moved in between is still found. The removal note
      names the check that stopped a failed removal, and only
      claims the shortcut was put back when it was.

    The record parameter is embedded in the script as a
    fallback copy (see _embedded_record_lines). It exists
    for the case the record file was meant to survive and
    did not: the data folder itself deleted by hand, backups
    and all. The removal then works from the embedded copy
    instead: the data folder is brought back holding only
    the removal's own state (the lock and the absence mark),
    a forge whose backup is gone is skipped rather than
    failed, with the removal note saying the backups went
    with the folder, and the shortcut goes back from the
    contents the record holds (an internet shortcut from its
    recorded text, checked against the recorded hash of the
    kept copy; a .lnk from its recorded properties) instead
    of from the kept copy. Everything else about the two
    stages is the same on either copy of the record.

    Hashing is certutil, part of Windows, run directly so no
    command shell ever parses the file paths. A lock file in
    the data folder keeps two launches from running the
    removal at once. Any failed check stops the removal where
    it is, leaves everything in place for the next launch,
    writes a short note next to the game, and the plain game
    still starts: a launch is never blocked and a backup is
    never deleted before the restore it protects has been
    verified.
    """
    target, prefix = _program_command()
    parts = [f'"{target}"']
    if prefix:
        parts.append(prefix)
    parts.append(f'--game "{game_dir}"')
    parts.append("launch")
    command = " ".join(parts)
    probe, probe_is_folder = _program_probe()
    check = "FolderExists" if probe_is_folder else "FileExists"
    record_path = _data_path(game_dir, data_dir) / CLEANUP_NAME
    lines = [
        f"' {LAUNCHER_MARKER} for Assassin's Creed Syndicate.",
        "' ForgeHand setup wrote this file into the game folder.",
        "' When the ForgeHand program is installed it runs the",
        "' mod sync first and then starts the game. When the",
        "' program is not there, ForgeHand itself was removed:",
        "' the launcher removes what is left, in two stages,",
        "' working from the cleanup record in the ForgeHandData",
        "' folder, or from the copy of that record embedded in",
        "' this script when the folder itself is gone. At the",
        "' first launch it puts every forge back",
        "' from its hash checked vanilla backup and leaves a",
        "' mark that the program was missing. At a second launch",
        "' in a row with the program still missing it puts the",
        "' game's shortcut back the way it was, deletes",
        "' ForgeHand's own files (the user's mod files in the",
        "' Mods folder are kept, and so is the vanilla backup",
        "' of any game file that could not be put back),",
        "' deletes this file last, and",
        "' only then starts the plain game. If any check fails",
        "' along the way the removal stops where it is,",
        "' everything is left in place, and the plain game",
        "' still starts.",
        "Option Explicit",
        "Dim shell, fso, cleanupFailReason",
        'Set shell = CreateObject("WScript.Shell")',
        'Set fso = CreateObject("Scripting.FileSystemObject")',
        f"If fso.{check}({_vbs_string(probe)}) Then",
        f"    shell.CurrentDirectory = "
        f"{_vbs_string(_program_working_dir(base_dir))}",
        f"    shell.Run {_vbs_string(command)}, 1, False",
        "Else",
        "    ForgeHandStartGame ForgeHandCleanup()",
        "End If",
        "",
        "Sub ForgeHandStartGame(url)",
        "    On Error Resume Next",
        '    CreateObject("Shell.Application").ShellExecute url',
        "End Sub",
        "",
        "Function ForgeHandCleanup()",
        f"    ForgeHandCleanup = {_vbs_string(GAME_LAUNCH_URL)}",
        "    On Error Resume Next",
        "    Dim recordPath, stream, text, url, dataDir, dummy",
        "    Dim lockPath, embedded",
        f"    recordPath = {_vbs_string(str(record_path))}",
        '    text = ""',
        "    embedded = False",
        "    If fso.FileExists(recordPath) Then",
        "        Set stream = fso.OpenTextFile(recordPath, 1, "
        "False, 0)",
        "        If Err.Number = 0 Then",
        "            text = stream.ReadAll",
        "            stream.Close",
        "        End If",
        "        Err.Clear",
        "    End If",
        "    If Len(text) = 0 Then",
        "        text = EmbeddedCleanupRecord()",
        "        embedded = True",
        "    End If",
        "    If Len(text) = 0 Then Exit Function",
        '    url = CleanupValue(text, "launch_url", 1, dummy)',
        "    If Len(url) > 0 Then ForgeHandCleanup = url",
        '    dataDir = CleanupValue(text, "data_dir", 1, dummy)',
        "    If Len(dataDir) = 0 Then Exit Function",
        "    If Not fso.FolderExists(dataDir) Then",
        "        If Not CleanupEnsureFolder(dataDir) Then "
        "Exit Function",
        "    End If",
        '    lockPath = dataDir & "\\cleanup.lock"',
        "    If Not CleanupTakeLock(lockPath) Then Exit Function",
        "    CleanupRun text, dataDir, embedded",
        "    fso.DeleteFile lockPath, True",
        "End Function",
        "",
        "Function CleanupEnsureFolder(path)",
        "    CleanupEnsureFolder = False",
        "    On Error Resume Next",
        "    Dim parent",
        "    If fso.FolderExists(path) Then",
        "        CleanupEnsureFolder = True",
        "        Exit Function",
        "    End If",
        "    parent = fso.GetParentFolderName(path)",
        "    If Len(parent) > 0 And Not "
        "fso.FolderExists(parent) Then",
        "        If Not CleanupEnsureFolder(parent) Then "
        "Exit Function",
        "    End If",
        "    fso.CreateFolder path",
        "    If Err.Number <> 0 Then Exit Function",
        "    CleanupEnsureFolder = fso.FolderExists(path)",
        "End Function",
        "",
        "Function CleanupTakeLock(lockPath)",
        "    CleanupTakeLock = False",
        "    On Error Resume Next",
        "    Dim modified, stream",
        "    If fso.FileExists(lockPath) Then",
        "        modified = fso.GetFile(lockPath)."
        "DateLastModified",
        "        If Err.Number <> 0 Then Exit Function",
        "        Err.Clear",
        '        If DateDiff("n", modified, Now) < 30 Then '
        "Exit Function",
        "        fso.DeleteFile lockPath, True",
        "        If Err.Number <> 0 Then Exit Function",
        "        Err.Clear",
        "    End If",
        "    Set stream = fso.CreateTextFile(lockPath, False)",
        "    If Err.Number <> 0 Then Exit Function",
        '    stream.WriteLine "ForgeHand cleanup is running."',
        "    stream.Close",
        "    CleanupTakeLock = True",
        "End Function",
        "",
        "Sub CleanupRun(text, dataDir, embedded)",
        "    On Error Resume Next",
        "    Dim pos, nextPos, gameFile, backup, expected, "
        "applied",
        "    Dim rc, failed, skipped, markPath, gameDir, stream",
        "    Dim shortcutRc, forgeNote, shortcutNote, stateNote",
        "    Dim filesNote",
        "    Dim skippedBackups, lostBackups",
        "    failed = False",
        "    skipped = False",
        "    lostBackups = False",
        "    skippedBackups = \"\"",
        "    pos = 1",
        "    Do",
        '        gameFile = CleanupValue(text, "game_file", '
        "pos, nextPos)",
        "        If Len(gameFile) = 0 Then Exit Do",
        "        pos = nextPos",
        '        backup = CleanupValue(text, "backup", pos, '
        "nextPos)",
        "        pos = nextPos",
        '        expected = CleanupValue(text, '
        '"vanilla_sha256", pos, nextPos)',
        "        pos = nextPos",
        '        applied = CleanupValue(text, '
        '"applied_sha256", pos, nextPos)',
        "        pos = nextPos",
        "        If Len(backup) = 0 Or Len(expected) = 0 Then",
        '            cleanupFailReason = "the removal record '
        'is missing a backup entry"',
        "            failed = True",
        "            Exit Do",
        "        End If",
        "        rc = CleanupRestoreForge(backup, expected, "
        "applied, gameFile, embedded)",
        "        If rc = 0 Then failed = True",
        "        If rc = 2 Then",
        "            If embedded And Not fso.FileExists(backup) "
        "Then",
        "                lostBackups = True",
        "            Else",
        "                skipped = True",
        "                skippedBackups = skippedBackups & "
        "backup & vbLf",
        "            End If",
        "        End If",
        "    Loop",
        '    gameDir = CleanupValue(text, "game_dir", 1, '
        "nextPos)",
        "    If failed Then",
        "        CleanupWriteNote gameDir, \"ForgeHand tried "
        "to remove itself because the program is gone, but "
        "the removal stopped: \" & cleanupFailReason & \". "
        "Everything was left in place, and the removal will "
        "run again at the next launch.\"",
        "        Exit Sub",
        "    End If",
        '    markPath = dataDir & "\\cleanup-absent.txt"',
        "    If Not fso.FileExists(markPath) Then",
        "        Set stream = fso.CreateTextFile(markPath, "
        "True)",
        "        If Err.Number = 0 Then",
        '            stream.WriteLine "The ForgeHand program '
        'was missing at the last launch."',
        "            stream.Close",
        "        End If",
        "        Err.Clear",
        "        Exit Sub",
        "    End If",
        "    If embedded Then",
        "        shortcutRc = CleanupRestoreShortcutEmbedded("
        "text)",
        "    Else",
        "        shortcutRc = CleanupRestoreShortcut(text)",
        "    End If",
        "    If shortcutRc = 0 Then",
        "        CleanupWriteNote gameDir, \"ForgeHand tried "
        "to remove itself because the program is gone, but "
        "the game shortcut could not be put back safely, so "
        "the removal stopped before anything was deleted. "
        "Everything was left in place, and the removal will "
        "run again at the next launch.\"",
        "        Exit Sub",
        "    End If",
        "    If Not CleanupDeleteState(dataDir, "
        "skippedBackups) Then",
        "        CleanupWriteNote gameDir, \"ForgeHand tried "
        "to remove itself because the program is gone, but "
        "some of its own files could not be deleted, so the "
        "removal stopped. Everything was left in place, "
        "and the removal will run again at the next "
        "launch.\"",
        "        Exit Sub",
        "    End If",
        "    If skipped Then",
        "        forgeNote = \"Your original forges were put "
        "back, except one or more game files that no longer "
        "matched what ForgeHand recorded (the game may have "
        "been updated or repaired); those files were left "
        "exactly as they are, and the recorded vanilla "
        "backup of each was kept in the ForgeHandData "
        "folder, because it is the only recorded copy of "
        "the original file. Delete that folder yourself "
        "once you no longer need the backup.\"",
        "        If lostBackups Then",
        "            forgeNote = forgeNote & \" The vanilla "
        "backups \" & _",
        "                        \"for one or more other "
        "forges were \" & _",
        "                        \"missing from the "
        "ForgeHandData folder, \" & _",
        "                        \"so those forges were left "
        "exactly as \" & _",
        "                        \"they are.\"",
        "        End If",
        "    ElseIf lostBackups Then",
        "        forgeNote = \"The vanilla backups for one or "
        "more \" & _",
        "                    \"forges were missing from the "
        "ForgeHandData \" & _",
        "                    \"folder, so those forges were "
        "left exactly \" & _",
        "                    \"as they are.\"",
        "    Else",
        "        forgeNote = \"Your original forges were put "
        "back.\"",
        "    End If",
        "    If shortcutRc = 1 Then",
        "        shortcutNote = \"The game shortcut was put "
        "back the way it was.\"",
        "    ElseIf shortcutRc = 2 Then",
        "        shortcutNote = \"There was no game shortcut "
        "to put back.\"",
        "    Else",
        "        shortcutNote = \"The shortcut now on the "
        "desktop is not the one ForgeHand set up, so it was "
        "left as it is.\"",
        "    End If",
        "    If skipped Then",
        "        stateNote = \"ForgeHand's own files were "
        "deleted, apart from the backups that were kept.\"",
        "    Else",
        "        stateNote = \"ForgeHand's own files were "
        "deleted.\"",
        "    End If",
        "    If embedded And Not fso.FolderExists(dataDir "
        "& \"\\Mods\") Then",
        "        filesNote = \"Your mod files were in the Mods "
        "folder \" & _",
        "                    \"inside the ForgeHandData folder, "
        "which was \" & _",
        "                    \"deleted, so they went with it.\"",
        "    Else",
        "        filesNote = \"Your mod files were kept, in "
        "the Mods \" & _",
        "                    \"folder inside the ForgeHandData "
        "folder.\"",
        "    End If",
        "    CleanupWriteNote gameDir, \"ForgeHand removed "
        "itself because the program is gone. \" & forgeNote "
        "& \" \" & shortcutNote & \" \" & stateNote & \" "
        "\" & filesNote",
        "    fso.DeleteFile WScript.ScriptFullName, True",
        "End Sub",
        "",
        "Sub CleanupWriteNote(gameDir, message)",
        "    On Error Resume Next",
        "    Dim stream",
        "    If Len(gameDir) = 0 Then Exit Sub",
        '    Set stream = fso.CreateTextFile(gameDir & '
        '"\\ForgeHand-removal.txt", True)',
        "    If Err.Number <> 0 Then Exit Sub",
        "    stream.WriteLine message",
        "    stream.Close",
        "End Sub",
        "",
        "Function CleanupRestoreForge(backup, expected, "
        "applied, gameFile, embedded)",
        "    CleanupRestoreForge = 0",
        "    On Error Resume Next",
        "    Dim tmp, current",
        '    cleanupFailReason = "a game file could not be '
        'put back"',
        '    tmp = gameFile & ".forgehand-new"',
        "    If fso.FileExists(gameFile) Then",
        "        current = CleanupHash(gameFile)",
        "        If Len(current) = 0 Then",
        '            cleanupFailReason = "a game file could '
        'not be checked"',
        "            Exit Function",
        "        End If",
        "        If current = LCase(expected) Then",
        "            CleanupRestoreForge = 1",
        "            Exit Function",
        "        End If",
        "    End If",
        "    If Not fso.FileExists(backup) Then",
        "        If embedded Then",
        "            CleanupRestoreForge = 2",
        "            Exit Function",
        "        End If",
        '        cleanupFailReason = "the backup for a game '
        'file is missing"',
        "        Exit Function",
        "    End If",
        "    If CleanupHash(backup) <> LCase(expected) Then",
        '        cleanupFailReason = "a backup did not match '
        'its recorded hash"',
        "        Exit Function",
        "    End If",
        "    If Not fso.FileExists(gameFile) Then",
        "        If fso.FileExists(tmp) Then",
        "            If CleanupHash(tmp) = LCase(expected) "
        "Then",
        "                fso.MoveFile tmp, gameFile",
        "                If Err.Number = 0 And "
        "fso.FileExists(gameFile) Then",
        "                    CleanupRestoreForge = 1",
        "                End If",
        "                Err.Clear",
        "                Exit Function",
        "            End If",
        "            fso.DeleteFile tmp, True",
        "            If Err.Number <> 0 Then Exit Function",
        "            Err.Clear",
        "        End If",
        "        fso.CopyFile backup, tmp, True",
        "        If Err.Number <> 0 Then Exit Function",
        "        If CleanupHash(tmp) <> LCase(expected) Then",
        "            fso.DeleteFile tmp, True",
        "            Exit Function",
        "        End If",
        "        fso.MoveFile tmp, gameFile",
        "        If Err.Number <> 0 Then Exit Function",
        "        If CleanupHash(gameFile) <> LCase(expected) "
        "Then Exit Function",
        "        CleanupRestoreForge = 1",
        "        Exit Function",
        "    End If",
        "    If Len(applied) = 0 Or current <> LCase(applied) "
        "Then",
        "        CleanupRestoreForge = 2",
        "        Exit Function",
        "    End If",
        "    If fso.FileExists(tmp) Then",
        "        fso.DeleteFile tmp, True",
        "        If Err.Number <> 0 Then Exit Function",
        "        Err.Clear",
        "    End If",
        "    fso.CopyFile backup, tmp, True",
        "    If Err.Number <> 0 Then Exit Function",
        "    If CleanupHash(tmp) <> LCase(expected) Then",
        "        fso.DeleteFile tmp, True",
        "        Exit Function",
        "    End If",
        "    fso.DeleteFile gameFile, True",
        "    If Err.Number <> 0 Then Exit Function",
        "    fso.MoveFile tmp, gameFile",
        "    If Err.Number <> 0 Then Exit Function",
        "    If CleanupHash(gameFile) <> LCase(expected) "
        "Then Exit Function",
        "    CleanupRestoreForge = 1",
        "End Function",
        "",
        "Function CleanupCurrentDesktop()",
        "    CleanupCurrentDesktop = \"\"",
        "    On Error Resume Next",
        "    Dim app, folder",
        '    Set app = CreateObject("Shell.Application")',
        "    If Err.Number <> 0 Then Exit Function",
        "    Err.Clear",
        '    Set folder = app.NameSpace("shell:Desktop")',
        "    If Err.Number <> 0 Then Exit Function",
        "    If folder Is Nothing Then Exit Function",
        "    CleanupCurrentDesktop = folder.Self.Path",
        "End Function",
        "",
        "Function CleanupRestoreShortcut(text)",
        "    CleanupRestoreShortcut = 0",
        "    On Error Resume Next",
        "    Dim copyPath, desktop, currentFile, originalFile, "
        "dummy",
        "    Dim target, hCopy, hTarget, wiredPath",
        '    currentFile = CleanupValue(text, "shortcut_file", '
        "1, dummy)",
        "    If Len(currentFile) = 0 Then",
        "        CleanupRestoreShortcut = 2",
        "        Exit Function",
        "    End If",
        "    desktop = CleanupCurrentDesktop()",
        "    If Len(desktop) = 0 Then",
        '        desktop = CleanupValue(text, "desktop", 1, '
        "dummy)",
        "    End If",
        '    originalFile = CleanupValue(text, '
        '"shortcut_original_file", 1, dummy)',
        "    If Len(desktop) = 0 Or Len(originalFile) = 0 "
        "Then Exit Function",
        '    target = desktop & "\\" & currentFile',
        '    wiredPath = ""',
        "    If fso.FileExists(target) Then",
        "        If Not CleanupIsWiredShortcut(target) Then",
        "            CleanupRestoreShortcut = 3",
        "            Exit Function",
        "        End If",
        "        wiredPath = target",
        "    Else",
        "        wiredPath = CleanupFindWiredShortcut(desktop)",
        "    End If",
        "    If Len(wiredPath) = 0 Then",
        "        CleanupRestoreShortcut = 2",
        "        Exit Function",
        "    End If",
        '    copyPath = CleanupValue(text, "shortcut_copy", 1, '
        "dummy)",
        "    If Len(copyPath) = 0 Then Exit Function",
        "    If Not fso.FileExists(copyPath) Then Exit Function",
        "    hCopy = CleanupHash(copyPath)",
        "    If Len(hCopy) = 0 Then Exit Function",
        '    If StrComp(wiredPath, desktop & "\\" & '
        "originalFile, vbTextCompare) <> 0 Then",
        "        fso.DeleteFile wiredPath, True",
        "        If Err.Number <> 0 Then Exit Function",
        "        Err.Clear",
        '        target = desktop & "\\" & originalFile',
        "    Else",
        "        target = wiredPath",
        "    End If",
        "    fso.CopyFile copyPath, target, True",
        "    If Err.Number <> 0 Then Exit Function",
        "    If Not fso.FileExists(target) Then Exit Function",
        "    hTarget = CleanupHash(target)",
        "    If Len(hTarget) = 0 Or hTarget <> hCopy Then "
        "Exit Function",
        "    CleanupRestoreShortcut = 1",
        "End Function",
        "",
        "Function CleanupRestoreShortcutEmbedded(text)",
        "    CleanupRestoreShortcutEmbedded = 0",
        "    On Error Resume Next",
        "    Dim kind, desktop, currentFile, originalFile, "
        "dummy",
        "    Dim target, wiredPath, stream, body, wantHash, "
        "gotHash",
        "    Dim link",
        '    currentFile = CleanupValue(text, "shortcut_file", '
        "1, dummy)",
        "    If Len(currentFile) = 0 Then",
        "        CleanupRestoreShortcutEmbedded = 2",
        "        Exit Function",
        "    End If",
        "    desktop = CleanupCurrentDesktop()",
        "    If Len(desktop) = 0 Then",
        '        desktop = CleanupValue(text, "desktop", 1, '
        "dummy)",
        "    End If",
        '    originalFile = CleanupValue(text, '
        '"shortcut_original_file", 1, dummy)',
        "    If Len(desktop) = 0 Or Len(originalFile) = 0 "
        "Then Exit Function",
        '    target = desktop & "\\" & currentFile',
        '    wiredPath = ""',
        "    If fso.FileExists(target) Then",
        "        If Not CleanupIsWiredShortcut(target) Then",
        "            CleanupRestoreShortcutEmbedded = 3",
        "            Exit Function",
        "        End If",
        "        wiredPath = target",
        "    Else",
        "        wiredPath = CleanupFindWiredShortcut(desktop)",
        "    End If",
        "    If Len(wiredPath) = 0 Then",
        "        CleanupRestoreShortcutEmbedded = 2",
        "        Exit Function",
        "    End If",
        '    kind = CleanupValue(text, "shortcut_kind", 1, '
        "dummy)",
        '    If StrComp(wiredPath, desktop & "\\" & '
        "originalFile, vbTextCompare) <> 0 Then",
        "        fso.DeleteFile wiredPath, True",
        "        If Err.Number <> 0 Then Exit Function",
        "        Err.Clear",
        '        target = desktop & "\\" & originalFile',
        "    Else",
        "        target = wiredPath",
        "    End If",
        "    If LCase(kind) = \"url\" Then",
        '        body = CleanupValue(text, "shortcut_text", 1, '
        "dummy)",
        "        If Len(body) = 0 Then Exit Function",
        "        Set stream = fso.CreateTextFile(target, True, "
        "False)",
        "        If Err.Number <> 0 Then Exit Function",
        "        stream.Write body",
        "        If Err.Number <> 0 Then",
        "            stream.Close",
        "            Exit Function",
        "        End If",
        "        stream.Close",
        '        wantHash = CleanupValue(text, '
        '"shortcut_sha256", 1, dummy)',
        "        If Len(wantHash) > 0 Then",
        "            gotHash = CleanupHash(target)",
        "            If Len(gotHash) = 0 Then Exit Function",
        "            If gotHash <> LCase(wantHash) Then Exit "
        "Function",
        "        End If",
        "        CleanupRestoreShortcutEmbedded = 1",
        "    ElseIf LCase(kind) = \"lnk\" Then",
        "        Set link = shell.CreateShortcut(target)",
        "        If Err.Number <> 0 Then Exit Function",
        '        link.TargetPath = CleanupValue(text, '
        '"shortcut_target", 1, dummy)',
        '        link.Arguments = CleanupValue(text, '
        '"shortcut_arguments", 1, dummy)',
        '        link.WorkingDirectory = CleanupValue(text, '
        '"shortcut_working_dir", 1, dummy)',
        '        If Len(CleanupValue(text, "shortcut_icon", '
        "1, dummy)) > 0 Then",
        '            link.IconLocation = CleanupValue(text, '
        '"shortcut_icon", 1, dummy)',
        "        End If",
        '        link.Description = CleanupValue(text, '
        '"shortcut_description", 1, dummy)',
        "        link.Save",
        "        If Err.Number <> 0 Then Exit Function",
        "        If Not fso.FileExists(target) Then Exit "
        "Function",
        "        CleanupRestoreShortcutEmbedded = 1",
        "    End If",
        "End Function",
        "",
        "Function CleanupIsWiredShortcut(path)",
        "    CleanupIsWiredShortcut = False",
        "    On Error Resume Next",
        "    Dim link, targetPath",
        '    If StrComp(fso.GetExtensionName(path), "lnk", '
        "vbTextCompare) <> 0 Then Exit Function",
        "    Set link = shell.CreateShortcut(path)",
        "    If Err.Number <> 0 Then Exit Function",
        "    targetPath = link.TargetPath",
        "    If Err.Number <> 0 Then Exit Function",
        '    If StrComp(fso.GetFileName(targetPath), '
        '"wscript.exe", vbTextCompare) <> 0 Then Exit '
        "Function",
        "    If InStr(1, link.Arguments, "
        "fso.GetFileName(WScript.ScriptFullName), "
        "vbTextCompare) = 0 Then Exit Function",
        "    CleanupIsWiredShortcut = True",
        "End Function",
        "",
        "Function CleanupFindWiredShortcut(desktop)",
        '    CleanupFindWiredShortcut = ""',
        "    On Error Resume Next",
        "    Dim folder, file",
        "    If Not fso.FolderExists(desktop) Then Exit Function",
        "    Set folder = fso.GetFolder(desktop)",
        "    For Each file In folder.Files",
        "        If CleanupIsWiredShortcut(file.Path) Then",
        "            CleanupFindWiredShortcut = file.Path",
        "            Exit Function",
        "        End If",
        "    Next",
        "End Function",
        "",
        "Function CleanupDeleteState(dataDir, keepPaths)",
        "    CleanupDeleteState = False",
        "    On Error Resume Next",
        "    Dim folder, subFolder, file, modsPath, leftover",
        "    Dim subPaths, filePaths, parts, i",
        "    If Not fso.FolderExists(dataDir) Then",
        "        CleanupDeleteState = True",
        "        Exit Function",
        "    End If",
        '    modsPath = ""',
        "    Set folder = fso.GetFolder(dataDir)",
        "    subPaths = \"\"",
        "    filePaths = \"\"",
        "    For Each subFolder In folder.SubFolders",
        '        If StrComp(subFolder.Name, "Mods", vbTextCompare) '
        "= 0 Then",
        "            modsPath = subFolder.Path",
        "        ElseIf CleanupHasKeptFile(subFolder.Path, "
        "keepPaths) Then",
        "            For Each file In subFolder.Files",
        "                If Not CleanupPathIsKept(file.Path, "
        "keepPaths) Then",
        "                    filePaths = filePaths & file.Path "
        "& vbLf",
        "                End If",
        "            Next",
        "        Else",
        "            subPaths = subPaths & subFolder.Path & vbLf",
        "        End If",
        "    Next",
        "    If Len(subPaths) > 0 Then",
        "        parts = Split(subPaths, vbLf)",
        "        For i = 0 To UBound(parts)",
        "            If Len(parts(i)) > 0 Then",
        "                fso.DeleteFolder parts(i), True",
        "                If Err.Number <> 0 Then Exit Function",
        "                Err.Clear",
        "            End If",
        "        Next",
        "    End If",
        "    For Each file In folder.Files",
        "        If Not CleanupPathIsKept(file.Path, "
        "keepPaths) Then",
        "            filePaths = filePaths & file.Path & vbLf",
        "        End If",
        "    Next",
        "    If Len(filePaths) > 0 Then",
        "        parts = Split(filePaths, vbLf)",
        "        For i = 0 To UBound(parts)",
        "            If Len(parts(i)) > 0 Then",
        "                fso.DeleteFile parts(i), True",
        "                If Err.Number <> 0 Then Exit Function",
        "                Err.Clear",
        "            End If",
        "        Next",
        "    End If",
        "    Set folder = fso.GetFolder(dataDir)",
        "    leftover = False",
        "    For Each subFolder In folder.SubFolders",
        "        If StrComp(subFolder.Path, modsPath, vbTextCompare) "
        "<> 0 Then",
        "            If CleanupHasKeptFile(subFolder.Path, "
        "keepPaths) Then",
        "                If subFolder.SubFolders.Count > 0 "
        "Then leftover = True",
        "                For Each file In subFolder.Files",
        "                    If Not CleanupPathIsKept(file.Path, "
        "keepPaths) Then leftover = True",
        "                Next",
        "            Else",
        "                leftover = True",
        "            End If",
        "        End If",
        "    Next",
        "    For Each file In folder.Files",
        "        If Not CleanupPathIsKept(file.Path, keepPaths) "
        "Then leftover = True",
        "    Next",
        "    If leftover Then Exit Function",
        "    If Len(modsPath) > 0 Then",
        "        If fso.GetFolder(modsPath).Files.Count = 0 And _",
        "           fso.GetFolder(modsPath).SubFolders.Count "
        "= 0 Then",
        "            fso.DeleteFolder modsPath, True",
        "            If Err.Number <> 0 Then Exit Function",
        "            Err.Clear",
        "        End If",
        "    End If",
        "    If fso.FolderExists(dataDir) Then",
        "        Set folder = fso.GetFolder(dataDir)",
        "        If folder.Files.Count = 0 And "
        "folder.SubFolders.Count = 0 Then",
        "            fso.DeleteFolder dataDir, True",
        "            If Err.Number <> 0 Then Exit Function",
        "            Err.Clear",
        "        End If",
        "    End If",
        "    CleanupDeleteState = True",
        "End Function",
        "",
        "Function CleanupPathIsKept(path, keepPaths)",
        "    CleanupPathIsKept = False",
        "    If Len(keepPaths) = 0 Then Exit Function",
        "    If InStr(1, vbLf & keepPaths, vbLf & path & "
        "vbLf, vbTextCompare) > 0 Then",
        "        CleanupPathIsKept = True",
        "    End If",
        "End Function",
        "",
        "Function CleanupHasKeptFile(folderPath, keepPaths)",
        "    CleanupHasKeptFile = False",
        "    If Len(keepPaths) = 0 Then Exit Function",
        "    If InStr(1, vbLf & keepPaths, vbLf & folderPath "
        "& \"\\\", vbTextCompare) > 0 Then",
        "        CleanupHasKeptFile = True",
        "    End If",
        "End Function",
        "",
        "Function CleanupHash(path)",
        '    CleanupHash = ""',
        "    On Error Resume Next",
        "    Dim exec, out, lines, i, line",
        '    Set exec = shell.Exec("certutil -hashfile """ & '
        'path & """ SHA256")',
        "    If Err.Number <> 0 Then Exit Function",
        "    out = exec.StdOut.ReadAll",
        '    out = Replace(out, vbCr, "")',
        "    lines = Split(out, vbLf)",
        "    For i = 0 To UBound(lines)",
        '        line = Replace(lines(i), " ", "")',
        "        If Len(line) = 64 Then",
        "            If CleanupIsHex(line) Then",
        "                CleanupHash = LCase(line)",
        "                Exit Function",
        "            End If",
        "        End If",
        "    Next",
        "End Function",
        "",
        "Function CleanupIsHex(text)",
        "    CleanupIsHex = True",
        "    Dim i, ch",
        "    For i = 1 To Len(text)",
        "        ch = Mid(text, i, 1)",
        '        If InStr("0123456789abcdefABCDEF", ch) = 0 '
        "Then",
        "            CleanupIsHex = False",
        "            Exit Function",
        "        End If",
        "    Next",
        "End Function",
        "",
        "Function CleanupValue(text, key, startAt, endAt)",
        "    Dim needle, p, i, ch, raw",
        '    CleanupValue = ""',
        "    endAt = Len(text) + 1",
        '    needle = """" & key & """: """',
        "    p = InStr(startAt, text, needle)",
        "    If p = 0 Then Exit Function",
        "    p = p + Len(needle)",
        "    i = p",
        "    Do While i <= Len(text)",
        "        ch = Mid(text, i, 1)",
        '        If ch = "\\" Then',
        "            i = i + 2",
        '        ElseIf ch = """" Then',
        "            Exit Do",
        "        Else",
        "            i = i + 1",
        "        End If",
        "    Loop",
        "    If i > Len(text) Then Exit Function",
        "    raw = Mid(text, p, i - p)",
        "    endAt = i + 1",
        "    CleanupValue = CleanupUnescape(raw)",
        "End Function",
        "",
        "Function CleanupUnescape(raw)",
        "    Dim i, out, ch, nxt",
        '    out = ""',
        "    i = 1",
        "    Do While i <= Len(raw)",
        "        ch = Mid(raw, i, 1)",
        '        If ch = "\\" And i < Len(raw) Then',
        "            nxt = Mid(raw, i + 1, 1)",
        '            If nxt = "n" Then',
        "                out = out & vbLf",
        "                i = i + 2",
        '            ElseIf nxt = "r" Then',
        "                out = out & vbCr",
        "                i = i + 2",
        '            ElseIf nxt = "t" Then',
        "                out = out & vbTab",
        "                i = i + 2",
        '            ElseIf nxt = "u" Then',
        '                out = out & ChrW(CLng("&H" & '
        "Mid(raw, i + 2, 4)))",
        "                i = i + 6",
        "            Else",
        "                out = out & nxt",
        "                i = i + 2",
        "            End If",
        "        Else",
        "            out = out & ch",
        "            i = i + 1",
        "        End If",
        "    Loop",
        "    CleanupUnescape = out",
        "End Function",
    ]
    lines += _embedded_record_lines(record)
    return "\r\n".join(lines) + "\r\n"


def _has_launcher_marker(path) -> bool:
    """Whether a file is a launcher setup wrote. The marker is
    looked for as raw bytes in both encodings the launcher has
    been written in: UTF-16 (current) and UTF-8 (earlier)."""
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return False
    return (LAUNCHER_MARKER.encode("utf-16-le") in raw
            or LAUNCHER_MARKER.encode("utf-8") in raw)


def _write_launcher(game_dir, base, data_dir=None,
                    record=None) -> Path:
    """Write the launcher into the game folder. A leftover
    launcher from an earlier setup (it carries the marker) is
    replaced; a file with the same name but no marker is not
    ours and is refused rather than overwritten.

    The record is the cleanup record embedded in the script
    as its fallback copy (see build_launcher_script). A
    caller that just wrote the record passes it; with none
    passed, the record is read back from the data folder, so
    any rewrite of the launcher carries the current record.
    With no record anywhere, the script is written with an
    empty fallback, exactly as before records were embedded.

    The file is written as UTF-16 with a byte order mark: the
    Windows script host reads .vbs files in the system ANSI
    code page unless a mark says otherwise, and a baked in
    path with characters outside that code page (Greek
    letters in a game folder name, for example) would be
    garbled, sending every launch down the plain game branch.
    """
    path = Path(game_dir) / LAUNCHER_NAME
    if path.exists() and not _has_launcher_marker(path):
        raise SetupError(
            f"a file named {LAUNCHER_NAME} is already in "
            "the game folder and ForgeHand did not write "
            "it, so it was left alone; rename or remove it "
            "yourself and run setup again")
    # Written through a temp file in the same folder and a
    # replace, like the config and the cleanup record, so a
    # setup stopped halfway leaves either the old launcher
    # or the whole new one, never a half written script a
    # launch could trip over. newline="" for the same reason
    # as in _run_vbs: the script text already carries \r\n
    # line endings, and text mode on Windows would double
    # each carriage return.
    if record is None:
        record = read_cleanup_record(
            _data_path(game_dir, data_dir))
    tmp = path.with_name(path.name + ".tmp")
    if tmp.exists():
        clear_readonly(tmp)
    tmp.write_text(build_launcher_script(game_dir, base,
                                         data_dir,
                                         record=record),
                   encoding="utf-16", newline="")
    if path.exists():
        clear_readonly(path)
    os.replace(tmp, path)
    return path


def _remove_launcher(path) -> bool:
    """Remove the launcher if it is still the file setup wrote
    (it carries the marker). Returns True when removed."""
    path = Path(path)
    if not path.exists():
        return False
    if not _has_launcher_marker(path):
        return False
    clear_readonly(path)
    path.unlink()
    return True


# ---------- pointing the game's shortcut at the launcher ----------

def _notify_shell_of_change(removed=None, added=None):
    """Tell the Windows shell that shortcut files on the
    desktop were removed and added, so Explorer redraws the
    desktop from the files that are really there.

    This is a platform seam, like read_shortcut. Wiring an
    internet shortcut swaps one file for another with the
    same display name (the .url is deleted, a .lnk takes its
    place), and Explorer does not always notice the swap on
    its own: it can keep drawing the removed file's icon next
    to the new one, so the desktop shows two icons for the
    game while only one shortcut file exists. The shell is
    told three things: the removed file as a delete, the
    added file as a create, and the folder holding them as
    changed (SHCNE_UPDATEDIR), which is the notice that makes
    Explorer reread a folder's contents. The file notices
    alone were not enough on a tested machine: the stale icon
    stayed until the shortcut was swapped back.

    The return value is a short status the caller can keep:
    "sent" when the shell was told, "not on Windows" off
    Windows, and "failed: <reason>" when the call could not
    be made. A failure is reported, never raised, because a
    desktop that redraws late is a display fault, never a
    reason to fail a setup or a restore that already
    succeeded."""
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


def _wscript_path() -> str:
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    return str(Path(root) / "System32" / "wscript.exe")


def _find_game_shortcut(desktop):
    """The game's own desktop shortcut, as a Path, or None.
    Ubisoft Connect and Epic both name it after the game; it
    can be a .lnk file or an internet shortcut (.url). The
    user's own desktop is searched first, then the Public
    desktop: an installer that ran for every user puts the
    shortcut there, and Windows shows the two merged, so a
    shortcut the user can see on their desktop can live in
    either folder."""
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


def _point_shortcut_at_launcher(shortcut, game_dir, launcher):
    """Point the game's desktop shortcut at the launcher and
    return the record unsetup needs to put it back. The
    shortcut keeps its file name and its icon."""
    arguments = f'"{launcher}"'
    if shortcut.suffix.lower() == ".url":
        info = read_url_shortcut(shortcut)
        icon = None
        if info["icon_file"]:
            icon = f"{info['icon_file']},{info['icon_index']}"
        link_path = shortcut.with_suffix(".lnk")
        update_shortcut(link_path, target=_wscript_path(),
                        arguments=arguments,
                        working_dir=str(game_dir),
                        icon_location=icon,
                        description=GAME_SHORTCUT_STEM)
        clear_readonly(shortcut)
        shortcut.unlink()
        notice = _notify_shell_of_change(removed=shortcut,
                                         added=link_path)
        return {"file": link_path.name, "kind": "url",
                "original_file": shortcut.name,
                "original_text": info["text"],
                "original_url": info["url"],
                "shell_notice": notice}, link_path
    original = read_shortcut(shortcut)
    update_shortcut(shortcut, target=_wscript_path(),
                    arguments=arguments,
                    working_dir=str(game_dir))
    return {"file": shortcut.name, "kind": "lnk",
            "original": original}, shortcut


def _shortcut_folder(record, desktop):
    """The folder the recorded shortcut file is in: the
    desktop setup was given, or the Public desktop when the
    file is there instead (setup wires a shortcut found on
    either, and the restore has to work on the one that is
    actually there). Falls back to the given desktop when
    the file is in neither."""
    name = record.get("file")
    if name:
        for folder in (Path(desktop), public_desktop_dir()):
            if folder is not None and (folder / name).exists():
                return folder
    return Path(desktop)


def _restore_shortcut(record, desktop, notes, copy_path=None):
    """Put the game's shortcut back the way setup found it.

    For an internet shortcut the restore copies the byte for
    byte copy setup kept in the data folder, when the caller
    can name it and it is still there: the recorded text went
    through a decode that replaces bytes it cannot read (see
    read_url_shortcut), so a shortcut stored in the system
    ANSI code page would come back damaged if it were rebuilt
    from the text. The text is the fallback for when the copy
    is gone, and it is exact for the UTF-8 files setup itself
    has ever seen written by the launchers.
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


def _reuse_recorded_shortcut(data_path, shortcut):
    """Recover the game's original shortcut record from the
    cleanup record in the data folder, when the desktop
    shortcut still points at the launcher.

    This is the reinstall after the program folder went away
    and a removal stopped halfway, or was never finished: the
    config next to the program is gone with the program, but
    the cleanup record and the byte for byte shortcut copy in
    the data folder survive, and they hold the true original.
    Recording the shortcut's current state instead would
    record ForgeHand's own wiring as the original, and a
    later restore would point the shortcut at a launcher that
    no longer exists. Returns (record, copy_path), or None
    when there is nothing safe to reuse.
    """
    if shortcut.suffix.lower() != ".lnk":
        return None
    try:
        props = read_shortcut(shortcut)
    except SetupError:
        return None
    if not props.get("target", "").lower().endswith(
            "wscript.exe"):
        return None
    if LAUNCHER_NAME not in props.get("arguments", ""):
        return None
    existing = read_cleanup_record(data_path)
    if not existing:
        return None
    copy = existing.get("shortcut_copy")
    if not copy or not Path(copy).exists():
        return None
    kind = existing.get("shortcut_kind")
    file_name = existing.get("shortcut_file")
    original_file = existing.get("shortcut_original_file")
    if not file_name or not original_file:
        return None
    if kind == "url":
        text = Path(copy).read_bytes().decode(
            "utf-8", errors="replace")
        record = {"file": file_name, "kind": "url",
                  "original_file": original_file,
                  "original_text": text,
                  "original_url": existing.get("launch_url")
                  or GAME_LAUNCH_URL}
        return record, Path(copy)
    if kind == "lnk":
        try:
            original = read_shortcut(copy)
        except SetupError:
            return None
        record = {"file": file_name, "kind": "lnk",
                  "original": original}
        return record, Path(copy)
    return None


def _shortcut_still_wired(shortcut_path) -> bool:
    """Whether the shortcut at this path currently points at
    the launcher.

    An internet shortcut is the original form, never the
    wired one: wiring replaces it with a .lnk. A .lnk counts
    as wired when its target is wscript.exe and its arguments
    name the launcher, the same test the launcher's own
    removal uses. A shortcut that cannot be read counts as
    wired: setup leaves a shortcut it cannot inspect alone
    rather than guess at it.
    """
    if Path(shortcut_path).suffix.lower() != ".lnk":
        return False
    try:
        props = read_shortcut(shortcut_path)
    except SetupError:
        return True
    return props.get("target", "").lower().endswith(
        "wscript.exe") and LAUNCHER_NAME in props.get(
            "arguments", "")


def _rewire_shortcut(game_dir, data_dir, base, config, found):
    """Point the game's shortcut at the launcher again, after
    a completed removal put the original back, and return
    (link, updated config).

    The removal deleted the byte for byte copy setup kept,
    so the copy is made again from the shortcut as it now
    stands. That is safe because what the removal put back
    is the original the config already records, and
    _point_shortcut_at_launcher records the shortcut it is
    given: the same original, read fresh.
    """
    launcher = Path(config["launcher"]) \
        if config.get("launcher") \
        else Path(game_dir) / LAUNCHER_NAME
    data_path = _data_path(game_dir, data_dir)
    data_path.mkdir(parents=True, exist_ok=True)
    copy_path = data_path / (SHORTCUT_COPY_PREFIX
                             + found.suffix.lower())
    shutil.copyfile(found, copy_path)
    record, link = _point_shortcut_at_launcher(
        found, game_dir, launcher)
    updated = dict(config)
    updated["shortcut"] = record
    updated["shortcut_copy"] = str(copy_path)
    updated["launcher"] = str(launcher)
    write_config(base, updated)
    return link, updated


# ---------- setup ----------

def _temp_folder_roots():
    """The folders that count as temporary for the
    run-from-zip guard: the configured system temp folder,
    and the current user's own temp folder under their
    profile."""
    return [Path(tempfile.gettempdir()),
            Path.home() / "AppData" / "Local" / "Temp"]


def _program_in_temp_folder(base) -> bool:
    """Whether the program folder sits inside a Windows temp
    folder.

    Running the program from inside the downloaded zip,
    without extracting it, is the common way to land there:
    Explorer extracts the program to a temp folder and runs
    it from there. Windows cleans temp folders out, so a
    setup recorded from one points at a program that is
    about to disappear, and the launcher would read that as
    a removal. Setup refuses instead (see _setup_first_run).
    Windows only: the frozen program ships for Windows, and
    the temp locations named here are Windows ones.
    """
    if sys.platform != "win32":
        return False
    base = Path(base)
    for root in _temp_folder_roots():
        if base == root or root in base.parents:
            return True
    home = Path.home()
    if (base == home or home in base.parents) and any(
            part.casefold() == "temp" for part in base.parts):
        return True
    return False


def _permission_message(error) -> str:
    """A plain words explanation for a setup write Windows
    refused, instead of the raw system error: what was being
    written, and the likely cause a user can act on."""
    where = ""
    if getattr(error, "filename", None):
        where = f" (the file was {error.filename})"
    return (
        "ForgeHand was not allowed to write a file it needs"
        f"{where}. This usually means a folder ForgeHand "
        "needs is protected by Windows: the program folder, "
        "when the program was put somewhere protected like "
        "Program Files, or the game folder itself. Move the "
        "ForgeHand program folder somewhere you can write "
        "to, such as your documents folder, and run setup "
        "again; if the game folder is the protected one, "
        "setup needs to run as a user who can write to it")


def setup_first_run(game_dir, forge_relpath=DEFAULT_FORGE,
                    data_dir=None, base_dir=None,
                    desktop=None) -> SetupResult:
    try:
        return _setup_first_run(
            Path(game_dir), forge_relpath,
            Path(data_dir) if data_dir else None,
            Path(base_dir) if base_dir else program_dir(),
            Path(desktop) if desktop else desktop_dir())
    except PermissionError as e:
        return SetupResult(False, _permission_message(e))
    except Exception as e:
        return SetupResult(False, str(e) or e.__class__.__name__)


def _same_recorded_path(recorded, current) -> bool:
    """Whether a path written into the config and a path given
    now name the same folder.

    The comparison normalizes the slash direction and drops a
    trailing slash, so the same folder typed two ways still
    matches. On Windows it also folds letter case: folders
    there are not case sensitive, and a game path the user
    types in a different case than the one setup recorded is
    the same folder, not a different setup to refuse. Off
    Windows, case stays significant, as it is on those
    filesystems.
    """
    if recorded is None or current is None:
        return recorded is None and current is None
    def norm(value):
        out = str(value).replace("\\", "/").rstrip("/")
        if sys.platform == "win32":
            out = out.casefold()
        return out
    return norm(recorded) == norm(current)


def _same_settings(existing, game_dir, forge_relpath, data_dir):
    return (_same_recorded_path(existing.get("game_dir"),
                                str(game_dir))
            and existing.get("forge") == forge_relpath
            and _same_recorded_path(
                existing.get("data_dir"),
                str(data_dir) if data_dir else None))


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


def _setup_first_run(game_dir, forge_relpath, data_dir, base,
                     desktop):
    if _program_in_temp_folder(base):
        raise SetupError(
            "ForgeHand is running from a temporary folder "
            f"({base}), which is what happens when the "
            "program is run from inside the downloaded zip "
            "file without being extracted first. Windows "
            "deletes files from temporary folders, so setup "
            "cannot work from there: extract the zip into a "
            "real folder, then run setup from there")
    if not game_dir.is_dir():
        raise SetupError(f"the game folder is not there: {game_dir}")
    forge_path = game_dir / Path(forge_relpath)
    if not forge_path.is_file():
        raise SetupError(
            f"the game forge is not in that folder: {forge_path}; "
            "setup only works on a Syndicate install")
    existing = read_config(base)
    if existing is not None:
        if not _same_settings(existing, game_dir, forge_relpath,
                              data_dir):
            raise SetupError(
                "ForgeHand is already set up for a different game "
                f"folder ({existing.get('game_dir')}); run unsetup "
                "first if you want to change it")
        if existing.get("version") == CONFIG_VERSION:
            launcher = Path(existing["launcher"]) \
                if existing.get("launcher") else None
            note = ""
            if launcher is not None and not launcher.exists():
                _write_launcher(game_dir, base, data_dir)
                note = ("; the launcher file in the game folder "
                        "had gone missing and was rewritten")
            config = existing
            recorded = existing.get("shortcut") or {}
            link = None
            found = None
            if recorded.get("file"):
                found = _find_game_shortcut(desktop)
            if found is not None:
                link = found
                if not _shortcut_still_wired(found):
                    # A completed removal put the original
                    # shortcut back and deleted the launcher:
                    # the install looks set up on paper, but
                    # nothing on the desktop runs the launcher
                    # anymore. Point the shortcut at it again
                    # and say so, instead of reporting a setup
                    # that cannot ever run.
                    link, config = _rewire_shortcut(
                        game_dir, data_dir, base, existing, found)
                    note += ("; the game's shortcut had been "
                             "put back the way it was, so it "
                             "was pointed at ForgeHand again")
            # keep the cleanup record in step as well; the
            # forge list in it is the handler's and is carried
            # through untouched. The desktop recorded in it is
            # the folder the shortcut actually sits in, which
            # is where the launcher's removal will look.
            _write_cleanup_record(
                game_dir, data_dir,
                found.parent if found is not None else desktop,
                config)
            # Refresh the copy of the record embedded in the
            # launcher, so the fallback the removal works from
            # when the data folder is gone matches the record
            # just written. Only when the launcher on disk is
            # the file setup wrote: a foreign file with the
            # launcher's name is left alone here, as everywhere.
            launcher_path = game_dir / LAUNCHER_NAME
            if launcher_path.exists() \
                    and _has_launcher_marker(launcher_path):
                _write_launcher(
                    game_dir, base, data_dir,
                    record=read_cleanup_record(
                        _data_path(game_dir, data_dir)))
            return SetupResult(
                True,
                "ForgeHand is already set up for this game folder"
                + note,
                link)
        # A version 1.0 record with the same settings: take the
        # old ForgeHand shortcut away and wire the game shortcut
        # up in its place.
        _remove_old_shortcut(base, desktop, existing)
    launcher_existed = (game_dir / LAUNCHER_NAME).exists()
    launcher = _write_launcher(game_dir, base, data_dir)
    data_path = _data_path(game_dir, data_dir)
    record_existed = (data_path / CLEANUP_NAME).exists()
    record = None
    link = None
    copy_path = None
    wired = False
    try:
        shortcut = _find_game_shortcut(desktop)
        if shortcut is not None:
            reuse = _reuse_recorded_shortcut(data_path, shortcut)
            if reuse is not None:
                # The shortcut already points at the launcher
                # and the data folder still holds the true
                # original: take the record from there instead
                # of recording ForgeHand's own wiring as the
                # original (see _reuse_recorded_shortcut).
                record, copy_path = reuse
                link = shortcut.parent / record["file"]
            else:
                # Keep a byte for byte copy of the game's
                # shortcut in the data folder before it is
                # changed. The launcher's removal path copies
                # it back, which restores the shortcut exactly
                # (name, target, arguments, working folder,
                # icon) without the script needing to know how
                # shortcuts work.
                data_path.mkdir(parents=True, exist_ok=True)
                copy_path = data_path / (
                    SHORTCUT_COPY_PREFIX
                    + shortcut.suffix.lower())
                shutil.copyfile(shortcut, copy_path)
                record, link = _point_shortcut_at_launcher(
                    shortcut, game_dir, launcher)
                wired = True
        config = {"version": CONFIG_VERSION,
                  "game_dir": str(game_dir),
                  "forge": forge_relpath,
                  "data_dir": str(data_dir) if data_dir else None,
                  "launcher": str(launcher),
                  "shortcut": record,
                  "shortcut_copy": (str(copy_path)
                                    if copy_path else None)}
        write_config(base, config)
        _write_cleanup_record(
            game_dir, data_dir,
            shortcut.parent if shortcut is not None else desktop,
            config)
        # Rewrite the launcher with the record embedded, now
        # that the record exists: the copy inside the script
        # is the fallback the removal works from when the
        # data folder itself is deleted.
        _write_launcher(
            game_dir, base, data_dir,
            record=read_cleanup_record(data_path))
    except Exception:
        # setup is all or nothing: undo the wiring best effort,
        # but only the wiring this run actually did; a reused
        # record and its kept copy predate this run and stay
        try:
            if record is not None and wired:
                _restore_shortcut(record, desktop, [], copy_path)
        except Exception:
            pass
        if copy_path is not None and wired:
            copy_path.unlink(missing_ok=True)
        if not record_existed:
            (data_path / CLEANUP_NAME).unlink(missing_ok=True)
        if not launcher_existed:
            try:
                _remove_launcher(launcher)
            except Exception:
                pass
        raise
    if record is None:
        return SetupResult(
            True,
            "ForgeHand is set up, but no desktop shortcut for "
            "the game was found, so there was no shortcut to "
            "point at ForgeHand; launching from Ubisoft Connect "
            "or the Epic launcher will not sync your mods. The "
            f"launcher file ({LAUNCHER_NAME}) is in the game "
            "folder, and a shortcut to it runs the sync and "
            "then the game",
            None)
    return SetupResult(
        True,
        "ForgeHand is set up: launch the game the way you "
        "always do, through its usual shortcut, and your mods "
        "are synced first. Nothing was added to your desktop",
        link)


# ---------- unsetup ----------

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
            True, "ForgeHand is not set up; nothing to remove")
    removed = []
    notes = []
    if config.get("version") == CONFIG_VERSION:
        _restore_shortcut(config.get("shortcut"), desktop, notes,
                          config.get("shortcut_copy"))
        if config.get("shortcut"):
            removed.append("the game's shortcut was put back "
                           "the way it was")
        launcher = config.get("launcher")
        if launcher and _remove_launcher(launcher):
            removed.append("the launcher file in the game folder")
    else:
        # a version 1.0 record: remove the shortcut it created
        recorded = config.get("shortcut")
        if isinstance(recorded, str):
            link_path = Path(recorded)
            # Only ever delete the file setup itself made: the
            # fixed shortcut name, in the desktop folder.
            if link_path.name == OLD_SHORTCUT_FILE \
                    and link_path.parent == desktop:
                if link_path.exists():
                    # A read-only file cannot be unlinked on
                    # Windows.
                    clear_readonly(link_path)
                    link_path.unlink()
                    removed.append("the desktop shortcut")
            else:
                notes.append(
                    "the shortcut recorded in the config does "
                    "not look like the one setup creates, so it "
                    "was left in place")
    cfg = config_path(base)
    if cfg.exists():
        # A read-only file cannot be unlinked on Windows.
        clear_readonly(cfg)
    cfg.unlink(missing_ok=True)
    removed.append("the config file")
    message = "removed " + " and ".join(removed)
    if notes:
        message += "; " + "; ".join(notes)
    message += ("; the game folder and its ForgeHand data were "
                "not touched")
    return SetupResult(True, message)
