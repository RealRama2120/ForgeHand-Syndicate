"""Behavioral tests for the launcher's removal procedures.

The launcher is a VBScript the suite cannot run here, so this
file carries a faithful Python port of its cleanup procedures
(CleanupValue with CleanupUnescape, the CleanupHash certutil
output rule, CleanupRestoreForge, CleanupRestoreShortcut,
CleanupRestoreShortcutEmbedded, CleanupDeleteState,
CleanupTakeLock, and the two stage flow in CleanupRun and
ForgeHandCleanup, including the fallback to the copy of the
record embedded in the launcher when the record file is gone)
and drives the port against fixture folders. The port follows the generated script
statement by statement, so a behavior pinned here is the
behavior the script is written to have; the text level tests
in test_setup.py pin that the generated script still matches
the port.

Where VBScript and Python differ, the difference is handled
explicitly: VBScript strings are sequences of UTF-16 code
units, so a character outside the Basic Multilingual Plane
arrives from the record's \\uXXXX escapes as a surrogate pair,
and the port combines the pair before a value is used as a
path, which is what the UTF-16 string already means on
Windows. Fixture shortcuts are small text files holding
target= and arguments= lines, standing in for the .lnk
properties the script reads through CreateShortcut, and
fixture paths use the host separator; the record format, the
extraction, and the decision order are the real ones.

The port's hashes are not computed directly: hash() builds
the canned output certutil would print for the file and
runs it through cleanup_hash_from_output, so the scenarios
exercise the script's parsing rule end to end, and a
failure shaped output (certutil's error text, with no
digest line) is what a hash that cannot be taken looks
like. The structural tests at the bottom read the generated
script itself and check that the port and the script agree
on the load bearing constants and rules.
"""
import hashlib
import json
import ntpath
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

GAME_LAUNCH_URL = "uplay://launch/1875/0"
LAUNCHER_NAME = "ForgeHandLaunch.vbs"


# ---------- CleanupValue and CleanupUnescape ----------

def cleanup_unescape(raw):
    """CleanupUnescape: \\n, \\r and \\t become the control
    characters, \\uXXXX becomes the UTF-16 code unit XXXX
    (ChrW of the hex value, so a surrogate pair stays a pair
    of code units), and any other escaped character becomes
    itself."""
    out = []
    i = 0
    while i < len(raw):
        ch = raw[i]
        if ch == "\\" and i < len(raw) - 1:
            nxt = raw[i + 1]
            if nxt == "n":
                out.append("\n")
                i += 2
            elif nxt == "r":
                out.append("\r")
                i += 2
            elif nxt == "t":
                out.append("\t")
                i += 2
            elif nxt == "u":
                out.append(chr(int(raw[i + 2:i + 6], 16)))
                i += 6
            else:
                out.append(nxt)
                i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def cleanup_value(text, key, start_at):
    """CleanupValue with the script's 1 based positions:
    returns (value, end_at), where end_at is the position
    just past the closing quote, or Len(text) + 1 with an
    empty value when the key is not found from start_at."""
    needle = '"' + key + '": "'
    p = text.find(needle, start_at - 1)
    if p < 0:
        return "", len(text) + 1
    p += len(needle)
    i = p
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            i += 2
        elif ch == '"':
            break
        else:
            i += 1
    else:
        return "", len(text) + 1
    return cleanup_unescape(text[p:i]), i + 2


def combine_utf16_units(value):
    """What a VBScript string means as a path: its UTF-16
    code units read as UTF-16. A surrogate pair becomes the
    one character it encodes; anything else is unchanged."""
    return value.encode("utf-16-le", "surrogatepass") \
        .decode("utf-16-le")


# ---------- CleanupHash ----------

def cleanup_hash_from_output(out):
    """The CleanupHash parsing rule, applied to certutil
    output: carriage returns are dropped, each line has its
    spaces removed, and the first line that is then exactly
    64 hex characters is the hash, lowercased."""
    out = out.replace("\r", "")
    for line in out.split("\n"):
        flat = line.replace(" ", "")
        if len(flat) == 64 and all(
                c in "0123456789abcdefABCDEF" for c in flat):
            return flat.lower()
    return ""


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


LOCK_STALE_MINUTES = 30


def certutil_success_output(path, digest):
    """The output certutil -hashfile prints for a file that
    hashed fine: a header line naming the file, the digest
    as space separated byte pairs on one line, and the
    success line. The sim feeds this through
    cleanup_hash_from_output, so a scenario exercises the
    parsing rule the script runs, not just the digest."""
    spaced = " ".join(
        digest[i:i + 2] for i in range(0, len(digest), 2))
    return ("SHA256 hash of " + str(path) + ":\n"
            + spaced + "\n"
            + "CertUtil: -hashfile command completed "
              "successfully.\n")


CERTUTIL_FAILURE_OUTPUT = (
    "CertUtil: -hashfile command FAILED: 0x80070002 "
    "(WIN32: 2 ERROR_FILE_NOT_FOUND)\n"
    "CertUtil: The system cannot find the file specified.\n")


# ---------- the removal itself ----------

class CleanupSim:
    """The port of ForgeHandCleanup and the procedures it
    calls. fail_reason mirrors the script's cleanupFailReason
    variable, which the removal note quotes."""

    def __init__(self, record_path, launcher_path,
                 embedded_text=None):
        self.record_path = Path(record_path)
        self.launcher = Path(launcher_path)
        # The text of the record copy embedded in the
        # launcher, which the script's EmbeddedCleanupRecord
        # function returns; the sim is handed it because it
        # cannot read it out of a fixture launcher file.
        self.embedded_text = embedded_text
        self.fail_reason = ""
        # A test sets this to make every certutil run print
        # its failure output instead of a digest.
        self.fail_hashing = False

    @staticmethod
    def _path(value):
        return Path(combine_utf16_units(value))

    def hash(self, path):
        # CleanupHash: certutil prints the digest as space
        # separated byte pairs, and the parsing rule takes
        # the first line that is then exactly 64 hex
        # characters. A file certutil cannot read (missing,
        # or the command itself failing) gets the failure
        # output instead, which has no digest line and the
        # rule turns into "".
        if self.fail_hashing:
            return cleanup_hash_from_output(
                CERTUTIL_FAILURE_OUTPUT)
        try:
            digest = _sha256(path)
        except OSError:
            return cleanup_hash_from_output(
                CERTUTIL_FAILURE_OUTPUT)
        return cleanup_hash_from_output(
            certutil_success_output(path, digest))

    def take_lock(self, lock_path, now=None):
        # CleanupTakeLock: a lock younger than the staleness
        # limit refuses; an older one is taken over. The
        # script creates its lock with CreateTextFile(path,
        # False), which fails rather than overwriting, so
        # the port creates its lock the same way: a lock
        # that appears after the age check still refuses
        # here instead of being replaced.
        now = time.time() if now is None else now
        if lock_path.exists():
            age_minutes = (now - lock_path.stat().st_mtime) / 60.0
            if age_minutes < LOCK_STALE_MINUTES:
                return False
            lock_path.unlink()
        try:
            fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT
                         | os.O_EXCL)
        except FileExistsError:
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write("ForgeHand cleanup is running.\n")
        return True

    def restore_forge(self, backup, expected, applied, game_file,
                      embedded=False):
        # CleanupRestoreForge: 0 failed (fail_reason says
        # which check), 1 restored or already vanilla,
        # 2 the game file matches neither recorded hash and
        # was left alone. Working from the embedded copy of
        # the record, a backup that is not there is also a 2:
        # the backups lived in the data folder whose loss is
        # the whole reason the embedded copy is in use, so
        # there is nothing to restore from and the forge is
        # skipped instead of the removal failing.
        self.fail_reason = "a game file could not be put back"
        tmp = Path(str(game_file) + ".forgehand-new")
        current = ""
        if game_file.exists():
            current = self.hash(game_file)
            if not current:
                self.fail_reason = "a game file could not be checked"
                return 0
            if current == expected.lower():
                return 1
        if not backup.exists():
            if embedded:
                return 2
            self.fail_reason = "the backup for a game file is missing"
            return 0
        if self.hash(backup) != expected.lower():
            self.fail_reason = "a backup did not match its recorded hash"
            return 0
        if not game_file.exists():
            if tmp.exists():
                if self.hash(tmp) == expected.lower():
                    tmp.replace(game_file)
                    return 1 if game_file.exists() else 0
                tmp.unlink()
            # No game file and no usable temp (a restore was
            # interrupted between deleting the game file and
            # moving the copy in, and the temp went with it):
            # the backup, already hash checked above, is
            # copied in the same way the swap below does it,
            # so the forge is whole again before anything is
            # deleted.
            shutil.copyfile(backup, tmp)
            if self.hash(tmp) != expected.lower():
                tmp.unlink()
                return 0
            tmp.replace(game_file)
            if not game_file.exists():
                return 0
            if self.hash(game_file) != expected.lower():
                return 0
            return 1
        if not applied or current != applied.lower():
            return 2
        if tmp.exists():
            tmp.unlink()
        shutil.copyfile(backup, tmp)
        if self.hash(tmp) != expected.lower():
            tmp.unlink()
            return 0
        game_file.unlink()
        tmp.replace(game_file)
        if self.hash(game_file) != expected.lower():
            return 0
        return 1

    def is_wired_shortcut(self, path):
        # CleanupIsWiredShortcut, against the fixture
        # shortcut files: a .lnk whose target is wscript.exe
        # and whose arguments name the launcher.
        if path.suffix.lower() != ".lnk":
            return False
        try:
            props = {}
            for line in path.read_text(
                    encoding="utf-8").splitlines():
                key, _, value = line.partition("=")
                props[key.strip()] = value
        except OSError:
            return False
        if ntpath.basename(props.get("target", "")).lower() \
                != "wscript.exe":
            return False
        return LAUNCHER_NAME.lower() in \
            props.get("arguments", "").lower()

    def find_wired_shortcut(self, desktop):
        # CleanupFindWiredShortcut: the first file on the
        # desktop that is the wired shortcut, under any name.
        if not desktop.is_dir():
            return None
        for entry in sorted(desktop.iterdir()):
            if entry.is_file() and self.is_wired_shortcut(entry):
                return entry
        return None

    def restore_shortcut(self, text):
        # CleanupRestoreShortcut: 0 failed, 1 restored,
        # 2 nothing to put back, 3 the file at the recorded
        # place is not the wired shortcut and was left alone.
        current_file, _ = cleanup_value(text, "shortcut_file", 1)
        if not current_file:
            return 2
        desktop_text, _ = cleanup_value(text, "desktop", 1)
        original_file, _ = cleanup_value(
            text, "shortcut_original_file", 1)
        if not desktop_text or not original_file:
            return 0
        desktop = self._path(desktop_text)
        target = desktop / current_file
        if target.exists():
            if not self.is_wired_shortcut(target):
                return 3
            wired = target
        else:
            wired = self.find_wired_shortcut(desktop)
        if wired is None:
            return 2
        copy_text, _ = cleanup_value(text, "shortcut_copy", 1)
        if not copy_text:
            return 0
        copy_path = self._path(copy_text)
        if not copy_path.exists():
            return 0
        h_copy = self.hash(copy_path)
        if not h_copy:
            return 0
        original_target = desktop / original_file
        if str(wired).lower() != str(original_target).lower():
            wired.unlink()
            target = original_target
        else:
            target = wired
        shutil.copyfile(copy_path, target)
        if not target.exists():
            return 0
        h_target = self.hash(target)
        if not h_target or h_target != h_copy:
            return 0
        return 1

    def restore_shortcut_embedded(self, text):
        # CleanupRestoreShortcutEmbedded: the same outcomes
        # as restore_shortcut (0 failed, 1 restored, 2
        # nothing to put back, 3 a foreign file left alone),
        # reached the same way, but the shortcut is put back
        # from the record itself, because the kept copy in
        # the data folder is gone in the case this serves. An
        # internet shortcut is written from its recorded
        # text and checked against the recorded hash of the
        # kept copy; a .lnk shortcut is written from its
        # recorded properties, which the fixture files hold
        # as target= and arguments= lines (the working
        # folder, icon and description the script also sets
        # have no fixture form).
        current_file, _ = cleanup_value(text, "shortcut_file", 1)
        if not current_file:
            return 2
        desktop_text, _ = cleanup_value(text, "desktop", 1)
        original_file, _ = cleanup_value(
            text, "shortcut_original_file", 1)
        if not desktop_text or not original_file:
            return 0
        desktop = self._path(desktop_text)
        target = desktop / current_file
        if target.exists():
            if not self.is_wired_shortcut(target):
                return 3
            wired = target
        else:
            wired = self.find_wired_shortcut(desktop)
        if wired is None:
            return 2
        original_target = desktop / original_file
        if str(wired).lower() != str(original_target).lower():
            wired.unlink()
            target = original_target
        else:
            target = wired
        kind, _ = cleanup_value(text, "shortcut_kind", 1)
        if kind.lower() == "url":
            body, _ = cleanup_value(text, "shortcut_text", 1)
            if not body:
                return 0
            target.write_bytes(body.encode("ascii"))
            want, _ = cleanup_value(text, "shortcut_sha256", 1)
            if want:
                got = self.hash(target)
                if not got or got != want.lower():
                    return 0
            return 1
        if kind.lower() == "lnk":
            link_target, _ = cleanup_value(
                text, "shortcut_target", 1)
            link_args, _ = cleanup_value(
                text, "shortcut_arguments", 1)
            write_link(target, link_target, link_args)
            return 1 if target.exists() else 0
        return 0

    @staticmethod
    def _inside(path, folder):
        return path == folder or folder in path.parents

    def _delete_folder(self, folder, keep):
        # A folder with nothing kept in it is deleted whole.
        # A folder holding a kept file loses only its other
        # contents, and goes away itself only if it ends up
        # empty.
        if not any(self._inside(k, folder) for k in keep):
            shutil.rmtree(folder)
            return
        for entry in sorted(folder.iterdir()):
            if entry.is_dir():
                self._delete_folder(entry, keep)
            elif entry not in keep:
                entry.unlink()
        if not any(folder.iterdir()):
            folder.rmdir()

    def delete_state(self, data_dir, keep=()):
        # CleanupDeleteState: ForgeHand's own files are
        # deleted; the Mods folder and the payloads in it are
        # kept, and so is the backup of any forge the restore
        # skipped (its game file was left exactly as it is,
        # so its vanilla copy stays as the way back). The
        # data folder only goes away when nothing but an
        # empty Mods folder was left in it.
        keep = {Path(p) for p in keep}
        try:
            if not data_dir.exists():
                return True
            mods = None
            for entry in sorted(data_dir.iterdir()):
                if entry.is_dir():
                    if entry.name.lower() == "mods":
                        mods = entry
                    else:
                        self._delete_folder(entry, keep)
            for entry in sorted(data_dir.iterdir()):
                if entry.is_file() and entry not in keep:
                    entry.unlink()
            leftover = False
            for entry in data_dir.iterdir():
                if entry.is_dir() and entry != mods \
                        and not any(self._inside(k, entry)
                                    for k in keep):
                    leftover = True
                if entry.is_file() and entry not in keep:
                    leftover = True
            if leftover:
                return False
            if mods is not None and not any(mods.iterdir()):
                mods.rmdir()
            if data_dir.exists() and not any(data_dir.iterdir()):
                data_dir.rmdir()
            return True
        except OSError:
            return False

    def write_note(self, game_dir, message):
        (game_dir / "ForgeHand-removal.txt").write_text(
            message + "\n", encoding="utf-8")

    def cleanup(self, now=None):
        # ForgeHandCleanup: returns the launch route the game
        # is then started by. The record file is read first;
        # when it is missing or empty, the copy embedded in
        # the launcher is used instead, and the data folder
        # is brought back (holding nothing but the removal's
        # own state) so the lock and the absence mark have
        # somewhere to live.
        url = GAME_LAUNCH_URL
        text = ""
        embedded = False
        if self.record_path.exists():
            text = self.record_path.read_bytes().decode("ascii")
        if not text:
            text = self.embedded_text or ""
            embedded = True
        if not text:
            return url
        found, _ = cleanup_value(text, "launch_url", 1)
        if found:
            url = found
        data_text, _ = cleanup_value(text, "data_dir", 1)
        if not data_text:
            return url
        data_dir = self._path(data_text)
        if not data_dir.exists():
            data_dir.mkdir(parents=True)
        lock = data_dir / "cleanup.lock"
        if not self.take_lock(lock, now=now):
            return url
        try:
            self.run(text, data_dir, embedded=embedded)
        finally:
            lock.unlink(missing_ok=True)
        return url

    def run(self, text, data_dir, embedded=False):
        # CleanupRun, both stages. Working from the embedded
        # copy, a forge skipped because its backup is gone
        # is counted apart from a forge skipped with its
        # backup kept: the note words the two differently,
        # and only the kept kind holds its backup back from
        # the state deletion.
        failed = False
        skipped = False
        lost_backups = False
        skipped_backups = []
        pos = 1
        while True:
            game_file, pos = cleanup_value(text, "game_file", pos)
            if not game_file:
                break
            backup, pos = cleanup_value(text, "backup", pos)
            expected, pos = cleanup_value(
                text, "vanilla_sha256", pos)
            applied, pos = cleanup_value(
                text, "applied_sha256", pos)
            if not backup or not expected:
                self.fail_reason = \
                    "the removal record is missing a backup entry"
                failed = True
                break
            rc = self.restore_forge(
                self._path(backup), expected, applied,
                self._path(game_file), embedded=embedded)
            if rc == 0:
                failed = True
            if rc == 2:
                if embedded and not self._path(backup).exists():
                    lost_backups = True
                else:
                    skipped = True
                    skipped_backups.append(self._path(backup))
        game_dir = self._path(cleanup_value(text, "game_dir", 1)[0])
        if failed:
            self.write_note(
                game_dir,
                "ForgeHand tried to remove itself because the "
                "program is gone, but the removal stopped: "
                + self.fail_reason + ". Everything was left "
                "in place, and the removal will run again at "
                "the next launch.")
            return
        mark = data_dir / "cleanup-absent.txt"
        if not mark.exists():
            mark.write_text(
                "The ForgeHand program was missing at the "
                "last launch.\n", encoding="utf-8")
            return
        if embedded:
            shortcut_rc = self.restore_shortcut_embedded(text)
        else:
            shortcut_rc = self.restore_shortcut(text)
        if shortcut_rc == 0:
            self.write_note(
                game_dir,
                "ForgeHand tried to remove itself because the "
                "program is gone, but the game shortcut could "
                "not be put back safely, so the removal "
                "stopped before anything was deleted. "
                "Everything was left in place, and the "
                "removal will run again at the next launch.")
            return
        if not self.delete_state(data_dir,
                                  keep=skipped_backups):
            self.write_note(
                game_dir,
                "ForgeHand tried to remove itself because the "
                "program is gone, but some of its own files "
                "could not be deleted, so the removal "
                "stopped. Everything was left in place, and "
                "the removal will run again at the next "
                "launch.")
            return
        if skipped:
            forge_note = (
                "Your original forges were put back, except "
                "one or more game files that no longer matched "
                "what ForgeHand recorded (the game may have "
                "been updated or repaired); those files were "
                "left exactly as they are.")
            if lost_backups:
                forge_note += (
                    " The vanilla backups for one or more "
                    "other forges were missing from the "
                    "ForgeHandData folder, so those forges "
                    "were left exactly as they are.")
        elif lost_backups:
            forge_note = (
                "The vanilla backups for one or more forges "
                "were missing from the ForgeHandData folder, "
                "so those forges were left exactly as they "
                "are.")
        else:
            forge_note = "Your original forges were put back."
        if shortcut_rc == 1:
            shortcut_note = "The game shortcut was put back the way it was."
        elif shortcut_rc == 2:
            shortcut_note = "There was no game shortcut to put back."
        else:
            shortcut_note = (
                "The shortcut now on the desktop is not the "
                "one ForgeHand set up, so it was left as it is.")
        if skipped:
            state_note = (
                "ForgeHand's own files were deleted, apart "
                "from the backups that were kept.")
        else:
            state_note = "ForgeHand's own files were deleted."
        if embedded and not (data_dir / "Mods").is_dir():
            files_note = (
                "Your mod files were in the Mods folder "
                "inside the ForgeHandData folder, which was "
                "deleted, so they went with it.")
        else:
            files_note = (
                "Your mod files were kept, in the Mods folder "
                "inside the ForgeHandData folder.")
        self.write_note(
            game_dir,
            "ForgeHand removed itself because the program is "
            "gone. " + forge_note + " " + shortcut_note + " "
            + state_note + " " + files_note)
        self.launcher.unlink(missing_ok=True)


# ---------- fixtures and scenarios ----------

def forge_entry(game_file, backup, vanilla, applied):
    return {"game_file": str(game_file),
            "backup": str(backup),
            "vanilla_sha256": hashlib.sha256(vanilla).hexdigest(),
            "applied_sha256": hashlib.sha256(applied).hexdigest()}


def write_link(path, target, arguments):
    path.write_text(f"target={target}\narguments={arguments}\n",
                    encoding="utf-8")


class CleanupSimTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-sim-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        self.data = self.game / "ForgeHandData"
        self.desktop = self.tmp / "desktop"
        self.desktop.mkdir(parents=True)
        (self.data / "backup").mkdir(parents=True)
        (self.data / "Mods").mkdir()
        self.launcher = self.game / LAUNCHER_NAME
        self.launcher.write_text("launcher stand-in",
                                 encoding="utf-8")
        self.vanilla = b"vanilla forge bytes"
        self.applied = b"built forge bytes"
        self.game_file = self.game / "dlc_14" / "DataPC_14_dlc.forge"
        self.game_file.parent.mkdir(parents=True)
        self.game_file.write_bytes(self.applied)
        self.backup = self.data / "backup" / "dlc_14.forge.vanilla"
        self.backup.write_bytes(self.vanilla)
        self.original_bytes = (
            b"[InternetShortcut]\r\nURL=uplay://launch/1875/0\r\n")
        self.copy = self.data / "shortcut-original.url"
        self.copy.write_bytes(self.original_bytes)
        self.link = self.desktop / "Assassin's Creed Syndicate.lnk"
        write_link(self.link, r"C:\Windows\System32\wscript.exe",
                   f'"{self.launcher}"')
        self.payload = self.data / "Mods" / \
            "2185_-_ACVI_CHR_P_JacobFrye.data"
        self.payload.write_bytes(b"payload bytes")
        (self.data / "forgehand.log").write_text(
            "log\n", encoding="utf-8")

    def record(self, forges=None, **over):
        if forges is None:
            forges = [forge_entry(self.game_file, self.backup,
                                  self.vanilla, self.applied)]
        rec = {"version": 1,
               "game_dir": str(self.game),
               "data_dir": str(self.data),
               "launcher": str(self.launcher),
               "desktop": str(self.desktop),
               "shortcut_kind": "url",
               "shortcut_file": self.link.name,
               "shortcut_original_file":
                   "Assassin's Creed Syndicate.url",
               "shortcut_copy": str(self.copy),
               "launch_url": GAME_LAUNCH_URL,
               "forges": forges}
        rec.update(over)
        return rec

    def write_record(self, rec=None):
        text = json.dumps(rec or self.record(), indent=2,
                          ensure_ascii=True)
        (self.data / "cleanup.json").write_text(
            text, encoding="utf-8", newline="")
        return text

    def sim(self):
        return CleanupSim(self.data / "cleanup.json", self.launcher)

    @property
    def note(self):
        path = self.game / "ForgeHand-removal.txt"
        return path.read_text(encoding="utf-8") \
            if path.exists() else None

    @property
    def mark(self):
        return self.data / "cleanup-absent.txt"

    def test_stage_1_restores_and_marks(self):
        self.write_record()
        url = self.sim().cleanup()
        self.assertEqual(url, GAME_LAUNCH_URL)
        # the forge is back to the vanilla bytes
        self.assertEqual(self.game_file.read_bytes(), self.vanilla)
        # the absence is marked, and everything else stays:
        # record, backup, launcher, wired shortcut, payloads
        self.assertTrue(self.mark.exists())
        self.assertTrue((self.data / "cleanup.json").exists())
        self.assertTrue(self.backup.exists())
        self.assertTrue(self.launcher.exists())
        self.assertTrue(self.link.exists())
        self.assertTrue(self.payload.exists())
        self.assertIsNone(self.note)

    def test_stage_2_restores_shortcut_and_deletes_state(self):
        self.write_record()
        sim = self.sim()
        sim.cleanup()
        sim.cleanup()
        # the original internet shortcut is back, byte for
        # byte, and the wired .lnk is gone
        restored = self.desktop / "Assassin's Creed Syndicate.url"
        self.assertEqual(restored.read_bytes(), self.original_bytes)
        self.assertFalse(self.link.exists())
        # the launcher deleted itself, and ForgeHand's own
        # state is gone; the data folder survives only
        # because the Mods folder and its payload are kept
        self.assertFalse(self.launcher.exists())
        self.assertEqual(
            sorted(p.name for p in self.data.iterdir()), ["Mods"])
        self.assertEqual(self.payload.read_bytes(), b"payload bytes")
        self.assertEqual(self.game_file.read_bytes(), self.vanilla)
        # the note claims only what happened
        self.assertIn("Your original forges were put back.",
                      self.note)
        self.assertIn("The game shortcut was put back the way "
                      "it was.", self.note)
        self.assertIn("Your mod files were kept", self.note)

    def test_stage_2_resumes_after_the_backups_are_gone(self):
        # A removal interrupted during stage 2, after the
        # state deletion took the backups but with the game
        # file already restored and the record still there:
        # the already vanilla check comes first, so the
        # removal can still finish.
        self.write_record()
        sim = self.sim()
        sim.cleanup()
        self.assertTrue(self.mark.exists())
        self.game_file.write_bytes(self.vanilla)
        shutil.rmtree(self.data / "backup")
        sim.cleanup()
        self.assertFalse(self.launcher.exists())
        restored = self.desktop / "Assassin's Creed Syndicate.url"
        self.assertEqual(restored.read_bytes(), self.original_bytes)
        self.assertIn("The game shortcut was put back", self.note)

    def test_failed_hash_abort(self):
        self.backup.write_bytes(b"corrupted backup bytes")
        self.write_record()
        self.sim().cleanup()
        # nothing moved: the built forge is still in place,
        # no mark was left, and the note names the check
        self.assertEqual(self.game_file.read_bytes(), self.applied)
        self.assertFalse(self.mark.exists())
        self.assertTrue(self.launcher.exists())
        self.assertTrue((self.data / "cleanup.json").exists())
        self.assertIn("a backup did not match its recorded hash",
                      self.note)
        self.assertIn("Everything was left in place", self.note)

    def test_missing_backup_abort_names_the_check(self):
        self.backup.unlink()
        self.write_record()
        self.sim().cleanup()
        self.assertEqual(self.game_file.read_bytes(), self.applied)
        self.assertIn("the backup for a game file is missing",
                      self.note)

    def test_unknown_bytes_forge_is_skipped_not_overwritten(self):
        updated = b"the game was updated after the build"
        self.game_file.write_bytes(updated)
        self.write_record()
        sim = self.sim()
        sim.cleanup()
        # stage 1: a skip is not a failure; the file is left
        # alone and the absence is still marked
        self.assertEqual(self.game_file.read_bytes(), updated)
        self.assertTrue(self.mark.exists())
        self.assertIsNone(self.note)
        sim.cleanup()
        # stage 2 completes around the skipped file, and the
        # note says it was left as it is
        self.assertEqual(self.game_file.read_bytes(), updated)
        self.assertFalse(self.launcher.exists())
        self.assertIn("no longer matched what ForgeHand recorded",
                      self.note)
        self.assertIn("left exactly as they are", self.note)

    def test_missing_forge_is_restored_from_the_backup(self):
        # The game file and the swap temp are both gone (a
        # restore was interrupted at the worst point, after
        # the game file was deleted and before the copy was
        # moved in): the hash checked backup is copied into
        # place, so the forge is whole again at stage 1, and
        # the backup is only deleted with the rest of the
        # state at stage 2.
        self.write_record()
        self.game_file.unlink()
        sim = self.sim()
        sim.cleanup()
        self.assertEqual(self.game_file.read_bytes(), self.vanilla)
        self.assertTrue(self.backup.exists())
        self.assertTrue(self.mark.exists())
        self.assertIsNone(self.note)
        sim.cleanup()
        self.assertEqual(self.game_file.read_bytes(), self.vanilla)
        self.assertFalse(self.backup.exists())
        self.assertFalse(self.launcher.exists())
        self.assertIn("Your original forges were put back.",
                      self.note)

    def test_skipped_forge_keeps_its_backup(self):
        # A forge the restore skipped (its bytes match
        # neither recorded hash) keeps its vanilla backup
        # through stage 2: the game file was left exactly as
        # it is, so the backup stays as the way back. The
        # data folder survives holding the backup and the
        # Mods folder; the rest of ForgeHand's state goes.
        updated = b"the game was updated after the build"
        self.game_file.write_bytes(updated)
        self.write_record()
        sim = self.sim()
        sim.cleanup()
        sim.cleanup()
        self.assertEqual(self.game_file.read_bytes(), updated)
        self.assertEqual(self.backup.read_bytes(), self.vanilla)
        self.assertEqual(self.payload.read_bytes(),
                         b"payload bytes")
        self.assertFalse((self.data / "cleanup.json").exists())
        self.assertFalse(self.launcher.exists())
        self.assertEqual(
            sorted(p.name for p in self.data.iterdir()),
            ["Mods", "backup"])

    def test_never_applied_record_shape_skips_the_forge(self):
        # A record whose applied hash is empty, the shape
        # written for a forge no build was ever put in place
        # for: a game file holding anything but the vanilla
        # bytes cannot be the recorded build, so it is
        # skipped rather than overwritten, the absence is
        # still marked at stage 1, and its backup is kept
        # through stage 2.
        entry = forge_entry(self.game_file, self.backup,
                            self.vanilla, self.applied)
        entry["applied_sha256"] = ""
        self.write_record(self.record(forges=[entry]))
        sim = self.sim()
        sim.cleanup()
        self.assertEqual(self.game_file.read_bytes(), self.applied)
        self.assertTrue(self.mark.exists())
        self.assertIsNone(self.note)
        sim.cleanup()
        self.assertEqual(self.game_file.read_bytes(), self.applied)
        self.assertEqual(self.backup.read_bytes(), self.vanilla)
        self.assertIn("left exactly as they are", self.note)

    def test_hash_comes_through_the_certutil_rule(self):
        # The sim's hash of a real file is the file's digest,
        # obtained by parsing canned certutil output with
        # the script's selection rule, and a file that is not
        # there hashes to "" the same way, from the failure
        # output with no digest line in it.
        sim = self.sim()
        self.assertEqual(
            sim.hash(self.game_file),
            hashlib.sha256(self.applied).hexdigest())
        self.assertEqual(
            cleanup_hash_from_output(CERTUTIL_FAILURE_OUTPUT),
            "")
        self.assertEqual(
            sim.hash(self.game_file.with_name("missing.forge")),
            "")

    def test_certutil_failure_refuses_the_restore(self):
        # certutil printing only its error text for every
        # file: no hash can be taken, so the game file cannot
        # be checked and the removal stops with that reason,
        # changing nothing.
        self.write_record()
        sim = self.sim()
        sim.fail_hashing = True
        self.assertEqual(sim.hash(self.game_file), "")
        sim.cleanup()
        self.assertEqual(self.game_file.read_bytes(), self.applied)
        self.assertFalse(self.mark.exists())
        self.assertTrue(self.backup.exists())
        self.assertTrue(self.launcher.exists())
        self.assertIn("a game file could not be checked",
                      self.note)

    def test_take_lock_never_overwrites_an_existing_lock(self):
        # The script creates its lock without overwriting,
        # so a refused take leaves the other run's lock file
        # exactly as it was, byte for byte; a takeover of a
        # stale lock is the only way the file's text changes.
        lock = self.data / "cleanup.lock"
        lock.write_text("another run was here first\n",
                        encoding="utf-8")
        sim = self.sim()
        self.assertFalse(sim.take_lock(lock))
        self.assertEqual(lock.read_text(encoding="utf-8"),
                         "another run was here first\n")
        old = time.time() - 31 * 60
        os.utime(lock, (old, old))
        self.assertTrue(sim.take_lock(lock))
        self.assertEqual(lock.read_text(encoding="utf-8"),
                         "ForgeHand cleanup is running.\n")

    def test_stale_lock_is_taken_over(self):
        self.write_record()
        lock = self.data / "cleanup.lock"
        lock.write_text("ForgeHand cleanup is running.\n",
                        encoding="utf-8")
        old = time.time() - 31 * 60
        os.utime(lock, (old, old))
        self.sim().cleanup()
        self.assertEqual(self.game_file.read_bytes(), self.vanilla)
        self.assertTrue(self.mark.exists())
        self.assertFalse(lock.exists())

    def test_fresh_lock_refuses(self):
        self.write_record()
        lock = self.data / "cleanup.lock"
        lock.write_text("ForgeHand cleanup is running.\n",
                        encoding="utf-8")
        self.sim().cleanup()
        # the other run keeps its lock and nothing is touched
        self.assertTrue(lock.exists())
        self.assertEqual(self.game_file.read_bytes(), self.applied)
        self.assertFalse(self.mark.exists())
        self.assertIsNone(self.note)

    def test_two_forge_record_is_walked_in_order(self):
        root_file = self.game / "DataPC.forge"
        root_vanilla = b"root vanilla bytes"
        root_applied = b"root built bytes"
        root_file.write_bytes(root_applied)
        root_backup = self.data / "backup" / "datapc.forge.vanilla"
        root_backup.write_bytes(root_vanilla)
        entries = [
            forge_entry(self.game_file, self.backup,
                        self.vanilla, self.applied),
            forge_entry(root_file, root_backup,
                        root_vanilla, root_applied)]
        text = self.write_record(self.record(forges=entries))
        # the position chaining extracts the entries in
        # record order, each field from just past the last
        seen = []
        pos = 1
        while True:
            game_file, pos = cleanup_value(text, "game_file", pos)
            if not game_file:
                break
            backup, pos = cleanup_value(text, "backup", pos)
            expected, pos = cleanup_value(
                text, "vanilla_sha256", pos)
            applied, pos = cleanup_value(
                text, "applied_sha256", pos)
            seen.append((game_file, backup, expected, applied))
        self.assertEqual(
            seen,
            [(e["game_file"], e["backup"], e["vanilla_sha256"],
              e["applied_sha256"]) for e in entries])
        # a lookup that finds nothing reports a position past
        # the end, so the walk cannot restart and loop
        value, end_at = cleanup_value(text, "game_file", pos)
        self.assertEqual(value, "")
        self.assertEqual(end_at, len(text) + 1)
        # and the run restores both forges
        self.sim().cleanup()
        self.assertEqual(self.game_file.read_bytes(), self.vanilla)
        self.assertEqual(root_file.read_bytes(), root_vanilla)

    def test_foreign_shortcut_is_left_alone(self):
        # The user renamed the wired shortcut and put a
        # shortcut of their own at the recorded name: stage 2
        # must not overwrite it, and the note must not claim
        # the shortcut was put back.
        write_link(self.link, r"C:\Games\other.exe", "")
        self.write_record()
        sim = self.sim()
        sim.cleanup()
        sim.cleanup()
        self.assertTrue(self.link.exists())
        self.assertIn("other.exe",
                      self.link.read_text(encoding="utf-8"))
        self.assertFalse(
            (self.desktop / "Assassin's Creed Syndicate.url")
            .exists())
        self.assertIn("is not the one ForgeHand set up, so it "
                      "was left as it is.", self.note)
        self.assertNotIn("The game shortcut was put back",
                         self.note)

    def test_renamed_wired_shortcut_is_removed(self):
        # The user renamed the wired shortcut: the recorded
        # file is missing, so the desktop is searched, the
        # renamed wired shortcut is removed rather than left
        # dead, and the original goes back under its own name.
        renamed = self.desktop / "Syndicate (renamed).lnk"
        self.link.rename(renamed)
        self.write_record()
        sim = self.sim()
        sim.cleanup()
        sim.cleanup()
        self.assertFalse(renamed.exists())
        restored = self.desktop / "Assassin's Creed Syndicate.url"
        self.assertEqual(restored.read_bytes(), self.original_bytes)
        self.assertIn("The game shortcut was put back", self.note)

    def embedded_text(self, rec=None):
        # The record as the launcher embeds it: the same
        # JSON, on one line, carrying the shortcut's own
        # contents (its text, and the kept copy's hash) that
        # the embedded restore works from.
        rec = rec or self.record()
        rec.setdefault(
            "shortcut_text",
            self.original_bytes.decode("ascii"))
        rec.setdefault(
            "shortcut_sha256",
            hashlib.sha256(self.original_bytes).hexdigest())
        return json.dumps(rec, ensure_ascii=True)

    def embedded_sim(self, rec=None):
        return CleanupSim(self.data / "cleanup.json",
                          self.launcher,
                          embedded_text=self.embedded_text(rec))

    def test_embedded_record_finishes_without_the_data_folder(self):
        # The acceptance case for the embedded copy: the
        # program folder and the whole ForgeHandData folder
        # were deleted by hand, backups and kept shortcut
        # copy and mod payloads with them. Two launches
        # through the wired shortcut: the game starts both
        # times, the forge restore is skipped gracefully
        # (nothing to restore from), the original shortcut
        # comes back byte for byte from the recorded text,
        # the launcher deletes itself, and the note says the
        # backups went with the folder.
        text = self.embedded_text()
        shutil.rmtree(self.data)
        sim = CleanupSim(self.data / "cleanup.json",
                         self.launcher, embedded_text=text)
        url = sim.cleanup()
        self.assertEqual(url, GAME_LAUNCH_URL)
        # stage 1: the absence is marked in the data folder
        # the launcher brought back for its own state, the
        # forge is left exactly as it is, and no note yet
        self.assertTrue(self.mark.exists())
        self.assertEqual(self.game_file.read_bytes(), self.applied)
        self.assertTrue(self.launcher.exists())
        self.assertTrue(self.link.exists())
        self.assertIsNone(self.note)
        url = sim.cleanup()
        self.assertEqual(url, GAME_LAUNCH_URL)
        # stage 2: the original shortcut is back byte for
        # byte and the wired one is gone
        restored = self.desktop / "Assassin's Creed Syndicate.url"
        self.assertEqual(restored.read_bytes(), self.original_bytes)
        self.assertFalse(self.link.exists())
        # the launcher deleted itself, the brought back data
        # folder went with the rest of the state, and the
        # forge is still the built bytes: its backup is gone
        self.assertFalse(self.launcher.exists())
        self.assertFalse(self.data.exists())
        self.assertEqual(self.game_file.read_bytes(), self.applied)
        self.assertIn("were missing from the ForgeHandData "
                      "folder, so those forges were left "
                      "exactly as they are.", self.note)
        self.assertIn("The game shortcut was put back the "
                      "way it was.", self.note)
        self.assertIn("they went with it", self.note)

    def test_embedded_record_with_the_forge_already_vanilla(self):
        # The data folder is gone but the forge was already
        # put back (or never built on): the already vanilla
        # check comes before the missing backup check, so
        # the removal completes and the note says the forges
        # were put back.
        self.game_file.write_bytes(self.vanilla)
        sim = self.embedded_sim()
        shutil.rmtree(self.data)
        sim.cleanup()
        sim.cleanup()
        self.assertEqual(self.game_file.read_bytes(), self.vanilla)
        self.assertFalse(self.launcher.exists())
        restored = self.desktop / "Assassin's Creed Syndicate.url"
        self.assertEqual(restored.read_bytes(), self.original_bytes)
        self.assertIn("Your original forges were put back.",
                      self.note)

    def test_embedded_record_rebuilds_a_lnk_shortcut(self):
        # A .lnk original: the wired shortcut has the
        # original's own name, and the embedded copy rebuilds
        # it from the recorded target and arguments once the
        # kept copy is gone with the data folder.
        rec = self.record(
            shortcut_kind="lnk",
            shortcut_original_file=self.link.name,
            shortcut_target=r"C:\Games\Syndicate\ACS.exe",
            shortcut_arguments="-playoffline",
            shortcut_working_dir=r"C:\Games\Syndicate",
            shortcut_icon="",
            shortcut_description="")
        sim = self.embedded_sim(rec)
        shutil.rmtree(self.data)
        sim.cleanup()
        sim.cleanup()
        self.assertTrue(self.link.exists())
        props = self.link.read_text(encoding="utf-8")
        self.assertIn(r"target=C:\Games\Syndicate\ACS.exe", props)
        self.assertIn("arguments=-playoffline", props)
        self.assertFalse(sim.is_wired_shortcut(self.link))
        self.assertFalse(self.launcher.exists())

    def test_record_file_wins_over_the_embedded_copy(self):
        # Both copies present: the record file is the one
        # used. The embedded copy here names a different
        # launch route and a data folder that is not there;
        # neither is followed.
        self.write_record()
        other = self.record(
            launch_url="uplay://launch/9999/0",
            data_dir=str(self.tmp / "elsewhere"))
        sim = CleanupSim(self.data / "cleanup.json",
                         self.launcher,
                         embedded_text=self.embedded_text(other))
        url = sim.cleanup()
        self.assertEqual(url, GAME_LAUNCH_URL)
        self.assertEqual(self.game_file.read_bytes(), self.vanilla)
        self.assertTrue(self.mark.exists())

    def test_astral_plane_character_in_the_game_path(self):
        # A game folder whose name holds a character outside
        # the Basic Multilingual Plane. The record stores it
        # as a \\uXXXX surrogate pair; CleanupUnescape turns
        # each escape into its UTF-16 code unit, exactly as
        # ChrW does, and the pair is the character.
        raw = cleanup_unescape("\\ud83d\\ude00")
        self.assertEqual(raw, "\ud83d\ude00")
        self.assertEqual(combine_utf16_units(raw), "\U0001F600")
        game = self.tmp / "game \U0001F600"
        data = game / "ForgeHandData"
        (data / "backup").mkdir(parents=True)
        (data / "Mods").mkdir()
        desktop = self.tmp / "astral desktop"
        desktop.mkdir()
        launcher = game / LAUNCHER_NAME
        launcher.write_text("launcher stand-in", encoding="utf-8")
        game_file = game / "dlc_14" / "DataPC_14_dlc.forge"
        game_file.parent.mkdir(parents=True)
        game_file.write_bytes(self.applied)
        backup = data / "backup" / "dlc_14.forge.vanilla"
        backup.write_bytes(self.vanilla)
        copy = data / "shortcut-original.url"
        copy.write_bytes(self.original_bytes)
        link = desktop / "Assassin's Creed Syndicate.lnk"
        write_link(link, r"C:\Windows\System32\wscript.exe",
                   f'"{launcher}"')
        rec = {"version": 1,
               "game_dir": str(game),
               "data_dir": str(data),
               "launcher": str(launcher),
               "desktop": str(desktop),
               "shortcut_kind": "url",
               "shortcut_file": link.name,
               "shortcut_original_file":
                   "Assassin's Creed Syndicate.url",
               "shortcut_copy": str(copy),
               "launch_url": GAME_LAUNCH_URL,
               "forges": [forge_entry(game_file, backup,
                                      self.vanilla, self.applied)]}
        text = json.dumps(rec, indent=2, ensure_ascii=True)
        (data / "cleanup.json").write_text(
            text, encoding="utf-8", newline="")
        # the value the scanner extracts is the surrogate
        # pair, and combined it is the real folder
        extracted, _ = cleanup_value(text, "game_dir", 1)
        self.assertEqual(combine_utf16_units(extracted), str(game))
        sim = CleanupSim(data / "cleanup.json", launcher)
        sim.cleanup()
        self.assertEqual(game_file.read_bytes(), self.vanilla)
        sim.cleanup()
        self.assertFalse(launcher.exists())
        self.assertEqual(
            (desktop / "Assassin's Creed Syndicate.url")
            .read_bytes(), self.original_bytes)


class ScriptAgreementTests(unittest.TestCase):
    """The port and the generated script, checked against
    each other on the rules the scenarios depend on. These
    read the script text build_launcher_script produces and
    assert on the structure of the relevant procedures, so a
    change to the script that alters a load bearing rule
    fails here even when every scenario still passes against
    the port alone."""

    @classmethod
    def setUpClass(cls):
        from forgehand.firstrun import build_launcher_script
        cls.script = build_launcher_script(
            Path("C:/Games/Assassin's Creed Syndicate"),
            Path("C:/Tools/forgehand"))

    @staticmethod
    def procedure(script, header):
        start = script.index(header)
        end = script.index("\r\nEnd ", start)
        return script[start:end]

    def test_lock_staleness_agrees(self):
        body = self.procedure(self.script,
                              "Function CleanupTakeLock")
        match = re.search(
            r'DateDiff\("n", modified, Now\) < (\d+)', body)
        self.assertIsNotNone(match)
        self.assertEqual(int(match.group(1)),
                         LOCK_STALE_MINUTES)
        # and the lock is created without overwriting, the
        # behavior take_lock mirrors with its exclusive open
        self.assertIn("CreateTextFile(lockPath, False)", body)

    def test_cleanup_hash_selection_agrees(self):
        body = self.procedure(self.script,
                              "Function CleanupHash")
        # The rule, in the script's own structure: each line
        # has its spaces removed, the line must then be
        # exactly 64 characters and hex, and the assignment
        # of its lowercase form is followed at once by an
        # exit, so the first matching line is the hash.
        flat = re.search(
            r'line = Replace\(lines\(i\), " ", ""\)', body)
        length = re.search(r"If Len\(line\) = 64 Then", body)
        hexed = re.search(r"If CleanupIsHex\(line\) Then", body)
        assign = re.search(
            r"CleanupHash = LCase\(line\)\s*\r\n\s*"
            r"Exit Function", body)
        for found in (flat, length, hexed, assign):
            self.assertIsNotNone(found)
        self.assertLess(flat.start(), length.start())
        self.assertLess(length.start(), hexed.start())
        self.assertLess(hexed.start(), assign.start())
        # the port's rule selects the same way on the same
        # shape of output: the first 64 hex line wins, and
        # it comes back lowercased
        digest = "AB" * 32
        out = ("header line\n" + digest + "\n"
               + "CD" * 32 + "\n")
        self.assertEqual(cleanup_hash_from_output(out),
                         digest.lower())

    def test_delete_state_mods_rule_agrees(self):
        body = self.procedure(self.script,
                              "Function CleanupDeleteState")
        # The comparison structure itself: the procedure
        # takes the kept paths as its second argument; a
        # subfolder whose name compares equal to Mods under
        # vbTextCompare becomes the kept modsPath; a folder
        # holding a kept file is picked apart file by file
        # instead; and the Else branch collects every other
        # subfolder by path, which is the collection
        # DeleteFolder is then called on.
        self.assertTrue(body.startswith(
            "Function CleanupDeleteState(dataDir, keepPaths)"))
        compare = re.search(
            r'StrComp\(subFolder\.Name, "Mods", '
            r'vbTextCompare\) = 0 Then\s*\r\n\s*'
            r"modsPath = subFolder\.Path\s*\r\n\s*"
            r"ElseIf CleanupHasKeptFile\(subFolder\.Path, "
            r"keepPaths\) Then\s*\r\n\s*"
            r"For Each file In subFolder\.Files\s*\r\n\s*"
            r"If Not CleanupPathIsKept\(file\.Path, "
            r"keepPaths\) Then\s*\r\n\s*"
            r"filePaths = filePaths & file\.Path & vbLf"
            r"\s*\r\n\s*End If\s*\r\n\s*Next\s*\r\n\s*"
            r"Else\s*\r\n\s*subPaths = subPaths & "
            r"subFolder\.Path", body)
        self.assertIsNotNone(compare)
        self.assertIn("fso.DeleteFolder parts(i), True", body)

    def test_embedded_fallback_structure_agrees(self):
        # The fallback's shape in ForgeHandCleanup: the
        # record file is read when it is there, the embedded
        # copy fills in when the text is still empty, the
        # data folder is brought back before the lock is
        # taken, and the run is told which copy it is working
        # from.
        body = self.procedure(self.script,
                              "Function ForgeHandCleanup")
        self.assertIn("text = EmbeddedCleanupRecord()", body)
        self.assertIn("CleanupEnsureFolder(dataDir)", body)
        self.assertIn("CleanupRun text, dataDir, embedded", body)
        self.assertLess(body.index("EmbeddedCleanupRecord()"),
                        body.index("CleanupTakeLock"))
        run = self.procedure(self.script, "Sub CleanupRun")
        self.assertTrue(run.startswith(
            "Sub CleanupRun(text, dataDir, embedded)"))
        self.assertIn("CleanupRestoreShortcutEmbedded(text)",
                      run)
        forge = self.procedure(self.script,
                               "Function CleanupRestoreForge")
        self.assertTrue(forge.startswith(
            "Function CleanupRestoreForge(backup, expected, "
            "applied, gameFile, embedded)"))
        # and in the forge restore, the already vanilla
        # return still comes before the missing backup
        # branch, which is what lets an embedded run finish
        # when the forge was already put back
        self.assertLess(
            forge.index("If current = LCase(expected) Then"),
            forge.index("If Not fso.FileExists(backup) Then"))

    def test_embedded_record_round_trip(self):
        # The record embedded in a script built with one
        # comes back out exactly: the EmbeddedCleanupRecord
        # string pieces, with the script's doubled quotes
        # undoubled and joined, are the record's JSON text,
        # the same text the scanner reads from the record
        # file. A script built with no record embeds an empty
        # string.
        from forgehand.firstrun import build_launcher_script
        rec = {"version": 1,
               "game_dir": "C:\\Games\\Assassin's Creed "
                           "Syndicate",
               "shortcut_text": "[InternetShortcut]\r\n"
                                "URL=uplay://launch/1875/0\r\n",
               "forges": [{"forge": "dlc_14\\DataPC_14_dlc"
                                     ".forge",
                           "applied_sha256": "ab" * 32}]}
        script = build_launcher_script(
            Path("C:/Games/Assassin's Creed Syndicate"),
            Path("C:/Tools/forgehand"), record=rec)
        body = self.procedure(script,
                              "Function EmbeddedCleanupRecord")
        pieces = re.findall(r'text = text & "(.*)"', body)
        joined = "".join(p.replace('""', '"') for p in pieces)
        self.assertEqual(joined,
                         json.dumps(rec, ensure_ascii=True))
        empty = self.procedure(self.script,
                               "Function EmbeddedCleanupRecord")
        self.assertNotIn("text = text &", empty)

    def test_restore_forge_missing_file_agrees(self):
        body = self.procedure(self.script,
                              "Function CleanupRestoreForge")
        # The missing game file branch, in the script's own
        # structure: the temp is tried first, and past it the
        # verified backup is copied to the temp, the temp is
        # hash checked, and only then moved into place, the
        # same order restore_forge follows in the port.
        branch = re.search(
            r"If Not fso\.FileExists\(gameFile\) Then(.*?)"
            r"CleanupRestoreForge = 1\s*\r\n\s*Exit Function",
            body, re.DOTALL)
        self.assertIsNotNone(branch)
        inner = branch.group(1)
        copied = inner.index("fso.CopyFile backup, tmp, True")
        checked = inner.index(
            "If CleanupHash(tmp) <> LCase(expected) Then",
            copied)
        moved = inner.index("fso.MoveFile tmp, gameFile",
                            checked)
        self.assertLess(copied, checked)
        self.assertLess(checked, moved)


if __name__ == "__main__":
    unittest.main()
