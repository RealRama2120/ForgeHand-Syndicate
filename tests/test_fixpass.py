"""Tests for the zero setup fix pass.

Each class pins one fix from the fix pass over the zero
setup rebuild (the FIX entries in
research/AUDIT_LOG_ZEROSETUP.md): the merged legacy folder
state adoption, the shortcut case fold, cleanup record
healing, read-only safe uninstall removal, the run lock
release, the record writer replace retry, the bootstrap
message and failure log, the bootstrap race guard, the
newer DLL removal, and the moved game folder restamp.

The deploy fixtures follow tests/test_bootstrap.py: a fake
game folder with a fixture forge, the program folder and a
marked dxgi.dll copied in by hand, and the CLI driven the
way the DLL drives it.
"""
import hashlib
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from forgehand import firstrun
from forgehand import handler as handler_module
from forgehand.cli import main as cli_main
from forgehand.handler import (LOCK_STALE_SECONDS, Handler, RunLock,
                               default_data_dir, read_cleanup_record,
                               sha256_file, write_cleanup_record)

FORGE_REL = "dlc_14/DataPC_14_dlc.forge"
DLL_BYTES = b"stand-in dxgi dll bytes ForgeHand/dxgi-proxy"
FOREIGN_DLL_BYTES = b"someone else's dxgi dll, no marker here"


class FixCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-fix-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.desktop = self.tmp / "desktop"
        self.desktop.mkdir()
        self.package = self.tmp / "package"
        self.package_program = self.package / "forgehand"
        self.package_program.mkdir(parents=True)
        (self.package_program / "forgehand.exe").write_bytes(
            b"stand-in program")
        (self.package / "dxgi.dll").write_bytes(DLL_BYTES)

    def make_game(self, name="game"):
        from test_forgehand import build_fixture_forge
        game = self.tmp / name
        forge = game / FORGE_REL
        forge.parent.mkdir(parents=True)
        build_fixture_forge(forge)
        return game

    def deploy(self, game):
        deployed = game / "forgehand"
        shutil.copytree(self.package_program, deployed)
        shutil.copy2(self.package / "dxgi.dll", game / "dxgi.dll")
        return deployed

    def place_payload(self, game):
        from test_forgehand import mod_payload
        mods = game / "ForgeHandData" / "Mods"
        mods.mkdir(parents=True, exist_ok=True)
        payload = mods / "0001_-_ACVI_Test_A.data"
        payload.write_bytes(mod_payload({111: b"CHANGED" * 20}))
        return payload

    def run_cli_captured(self, argv, program):
        out = io.StringIO()
        with mock.patch.object(firstrun, "program_dir",
                               lambda: program), \
                mock.patch.object(firstrun, "desktop_dir",
                                  lambda: self.desktop), \
                redirect_stdout(out):
            rc = cli_main(argv)
        return rc, out.getvalue()

    def first_sync(self, name="game"):
        game = self.make_game(name)
        deployed = self.deploy(game)
        self.place_payload(game)
        rc, out = self.run_cli_captured(
            ["--game", str(game), "sync"], deployed)
        self.assertEqual(rc, 0, out)
        return game, deployed


class MergedFolderTests(FixCase):
    """FIX-001 (WIN-CASE-03): a merged legacy data and
    program folder gives its handler state up to the new
    data folder and keeps its program files."""

    def build_merged(self, sentinel_first=True):
        game = self.make_game()
        legacy = game / "ForgeHand"
        legacy.mkdir()
        sentinel = legacy / "forgehand.exe"
        journal = legacy / "journal.json"
        backup_dir = legacy / "backup"
        mods = legacy / "Mods"
        record = legacy / "cleanup.json"
        log = legacy / "forgehand.log"

        def plant_sentinel():
            sentinel.write_bytes(b"program")

        def plant_state():
            journal.write_text('{"state": "applied"}',
                               encoding="utf-8")
            backup_dir.mkdir()
            (backup_dir / "one.vanilla").write_bytes(
                b"the recorded vanilla backup bytes")
            mods.mkdir()
            (mods / "keep.data").write_bytes(b"a user payload")
            record.write_text("{}", encoding="utf-8")
            log.write_text("a log line\n", encoding="utf-8")

        if sentinel_first:
            plant_sentinel()
            plant_state()
        else:
            plant_state()
            plant_sentinel()
        return game, legacy

    def check_adoption(self, game, legacy):
        new = game / "ForgeHandData"
        self.assertEqual(default_data_dir(game), new)
        self.assertEqual((new / "journal.json").read_text(
            encoding="utf-8"), '{"state": "applied"}')
        backup = new / "backup" / "one.vanilla"
        self.assertEqual(backup.read_bytes(),
                         b"the recorded vanilla backup bytes")
        # the backup in the new folder is the adopted one,
        # never a copy of the forge currently installed
        self.assertNotEqual(
            backup.read_bytes(), (game / FORGE_REL).read_bytes())
        self.assertEqual((new / "Mods" / "keep.data").read_bytes(),
                         b"a user payload")
        self.assertTrue((new / "cleanup.json").exists())
        self.assertTrue((new / "forgehand.log").exists())
        # the program files stay exactly where they were
        self.assertTrue(legacy.is_dir())
        self.assertEqual((legacy / "forgehand.exe").read_bytes(),
                         b"program")
        self.assertFalse((legacy / "journal.json").exists())

    def test_merged_folder_sentinel_first(self):
        game, legacy = self.build_merged(sentinel_first=True)
        self.check_adoption(game, legacy)

    def test_merged_folder_state_first(self):
        game, legacy = self.build_merged(sentinel_first=False)
        self.check_adoption(game, legacy)

    def test_merged_folder_with_a_config_sentinel(self):
        game = self.make_game()
        legacy = game / "ForgeHand"
        legacy.mkdir()
        (legacy / "forgehand.json").write_text("{}")
        (legacy / "journal.json").write_text("{}")
        self.assertEqual(default_data_dir(game),
                         game / "ForgeHandData")
        self.assertTrue(
            (game / "ForgeHandData" / "journal.json").exists())
        self.assertTrue((legacy / "forgehand.json").exists())

    def test_sentinel_alone_still_adopts_nothing(self):
        game = self.make_game()
        legacy = game / "ForgeHand"
        legacy.mkdir()
        (legacy / "forgehand.exe").write_bytes(b"program")
        self.assertEqual(default_data_dir(game),
                         game / "ForgeHandData")
        self.assertFalse((game / "ForgeHandData").exists())
        self.assertTrue((legacy / "forgehand.exe").exists())


class ShortcutCaseTests(FixCase):
    """FIX-002 (WIN-CASE-07): the wired shortcut test folds
    case on the launcher name in the arguments the same way
    it folds the target."""

    def test_wired_shortcut_in_another_case_is_wired(self):
        with mock.patch.object(
                firstrun, "read_shortcut",
                lambda path: {
                    "target": "C:\\Windows\\System32\\WSCRIPT.EXE",
                    "arguments": '"FORGEHANDLAUNCH.VBS"',
                    "working_dir": "", "icon_location": "",
                    "description": ""}):
            self.assertTrue(firstrun._shortcut_still_wired(
                self.tmp / "game.lnk"))


class RecordHealingTests(FixCase):
    """FIX-003 (HAN-011, HAN-002, ADV-001): a sync heals a
    missing or damaged cleanup record, and restores the
    install fields from the config afterwards."""

    def assert_full_record(self, game, deployed):
        record = read_cleanup_record(game / "ForgeHandData")
        self.assertIsNotNone(record)
        config = firstrun.read_config(deployed)
        self.assertEqual(record["version"], 2)
        self.assertEqual(record["program_dir"], str(deployed))
        self.assertEqual(record["dll"], str(game / "dxgi.dll"))
        self.assertEqual(record["dll_sha256"],
                         config["dll_sha256"])
        self.assertEqual(len(record["forges"]), 1)
        entry = record["forges"][0]
        self.assertEqual(entry["game_file"], str(game / FORGE_REL))
        return record

    def sync_again(self, game, deployed):
        rc, out = self.run_cli_captured(
            ["--game", str(game), "sync"], deployed)
        self.assertEqual(rc, 0, out)

    def test_deleted_record_is_restored_by_a_no_op_sync(self):
        game, deployed = self.first_sync()
        (game / "ForgeHandData" / "cleanup.json").unlink()
        self.sync_again(game, deployed)
        self.assert_full_record(game, deployed)

    def test_damaged_record_is_restored_by_a_no_op_sync(self):
        game, deployed = self.first_sync()
        (game / "ForgeHandData" / "cleanup.json").write_bytes(
            b"not json {")
        self.sync_again(game, deployed)
        self.assert_full_record(game, deployed)

    def test_stripped_dll_hash_is_restored_and_forges_kept(self):
        game, deployed = self.first_sync()
        path = game / "ForgeHandData" / "cleanup.json"
        record = json.loads(path.read_bytes().decode("utf-8"))
        forges_before = record["forges"]
        del record["dll_sha256"]
        path.write_text(json.dumps(record), encoding="utf-8")
        self.sync_again(game, deployed)
        healed = self.assert_full_record(game, deployed)
        self.assertEqual(healed["forges"], forges_before)

    def test_config_without_record_install_fields_is_repaired(self):
        # the ADV-001 state: the config was written, the
        # cleanup record never got its install fields
        game, deployed = self.first_sync()
        path = game / "ForgeHandData" / "cleanup.json"
        record = json.loads(path.read_bytes().decode("utf-8"))
        for field in ("program_dir", "dll", "dll_sha256"):
            record.pop(field, None)
        path.write_text(json.dumps(record), encoding="utf-8")
        self.sync_again(game, deployed)
        self.assert_full_record(game, deployed)

    def test_handler_sync_heals_a_deleted_record(self):
        game = self.make_game()
        data = game / "ForgeHandData"
        handler = Handler(game, FORGE_REL, data)
        mod = self.place_payload(game)
        result = handler.apply([mod])
        self.assertTrue(result.ok, result.message)
        (data / "cleanup.json").unlink()
        result = handler.sync(data / "Mods")
        self.assertTrue(result.ok, result.message)
        record = read_cleanup_record(data)
        self.assertIsNotNone(record)
        self.assertEqual(len(record["forges"]), 1)


class UninstallRemovalTests(FixCase):
    """FIX-004 (WPOS-001): tree removal clears read-only
    files instead of dying, and the CLI reports a removal
    failure in plain words with a nonzero exit."""

    def make_readonly(self, path):
        path.chmod(stat.S_IRUSR)

    def test_onexc_handler_clears_readonly_and_retries(self):
        target = self.tmp / "locked.txt"
        target.write_bytes(b"x")
        self.make_readonly(target)
        firstrun._rmtree_onexc(os.unlink, str(target),
                               PermissionError("denied"))
        self.assertFalse(target.exists())

    def test_remove_install_state_with_readonly_files(self):
        game = self.make_game()
        data = game / "ForgeHandData"
        (data / "backup").mkdir(parents=True)
        locked = data / "backup" / "one.vanilla"
        locked.write_bytes(b"backup")
        self.make_readonly(locked)
        (data / "Mods").mkdir()
        (data / "Mods" / "keep.data").write_bytes(b"payload")
        notes = firstrun.remove_install_state(game, str(data))
        self.assertTrue(notes)
        self.assertFalse((data / "backup").exists())
        self.assertTrue((data / "Mods" / "keep.data").exists())

    def test_remove_program_folder_with_readonly_files(self):
        game = self.make_game()
        program = game / "forgehand"
        program.mkdir()
        locked = program / "forgehand.exe"
        locked.write_bytes(b"program")
        self.make_readonly(locked)
        removed = firstrun.remove_game_program_folder(
            game, self.tmp / "elsewhere")
        self.assertTrue(removed)
        self.assertFalse(program.exists())

    def test_uninstall_reports_a_removal_failure_plainly(self):
        game, deployed = self.first_sync()
        with mock.patch.object(
                firstrun, "remove_install_state",
                side_effect=PermissionError("a file is open")):
            rc, out = self.run_cli_captured(["uninstall"],
                                            deployed)
        self.assertEqual(rc, 1, out)
        self.assertIn("uninstall failed", out)
        self.assertNotIn("Traceback", out)


class RunLockReleaseTests(FixCase):
    """FIX-005 (WPOS-002): release removes even a read-only
    lock file, through the same clearing path as takeover."""

    def test_release_removes_a_readonly_lock_file(self):
        data = self.tmp / "data"
        lock = RunLock(data)
        lock.acquire()
        lock.path.chmod(stat.S_IRUSR)
        lock.release()
        self.assertFalse(lock.path.exists())


class ReplaceRetryTests(FixCase):
    """FIX-006 (WIN-017): the two record writers ride out a
    briefly held destination and surface a lasting one."""

    def flaky_replace(self, failures):
        real_replace = os.replace
        state = {"count": 0}

        def fake(src, dst):
            state["count"] += 1
            if state["count"] <= failures:
                raise PermissionError("the file is held open")
            return real_replace(src, dst)
        return fake

    def test_write_config_retries_then_succeeds(self):
        base = self.tmp / "base"
        with mock.patch("os.replace",
                        side_effect=self.flaky_replace(2)):
            firstrun.write_config(base, {"version": 3,
                                         "game_dir": "x"})
        self.assertEqual(
            firstrun.read_config(base)["game_dir"], "x")

    def test_write_config_surfaces_a_lasting_failure(self):
        base = self.tmp / "base"
        with mock.patch("os.replace",
                        side_effect=PermissionError("held")):
            with self.assertRaises(PermissionError):
                firstrun.write_config(base, {"version": 3,
                                             "game_dir": "x"})

    def test_cleanup_record_write_retries_then_succeeds(self):
        data = self.tmp / "data"
        with mock.patch("os.replace",
                        side_effect=self.flaky_replace(2)):
            write_cleanup_record(data, {"version": 2,
                                        "forges": []})
        self.assertEqual(read_cleanup_record(data)["version"], 2)

    def test_cleanup_record_write_surfaces_a_lasting_failure(self):
        data = self.tmp / "data"
        with mock.patch("os.replace",
                        side_effect=PermissionError("held")):
            with self.assertRaises(PermissionError):
                write_cleanup_record(data, {"version": 2,
                                            "forges": []})


class WordingTests(FixCase):
    """FIX-007 (HAN-015, HAN-018): the stale shortcut story
    and the word background are gone from the source text."""

    def test_watcher_docstring_matches_the_current_design(self):
        text = (Path(__file__).resolve().parent.parent
                / "src" / "forgehand" / "watcher.py").read_text(
                    encoding="utf-8")
        self.assertNotIn("desktop shortcut", text)
        self.assertNotIn("generated\nlauncher", text)
        self.assertIn("however the game is", text)

    def test_package_docstring_drops_background(self):
        text = (Path(__file__).resolve().parent.parent
                / "src" / "forgehand" / "__init__.py").read_text(
                    encoding="utf-8")
        self.assertNotIn("background handler", text)


class BootstrapMessageTests(FixCase):
    """FIX-008 (BST-011): a migrated bootstrap does not claim
    no shortcut was changed."""

    def bootstrap(self, game, deployed):
        result = firstrun.bootstrap_install(
            game, FORGE_REL, None, deployed, self.desktop)
        self.assertTrue(result.ok, result.message)
        return result.message

    def test_plain_bootstrap_message(self):
        game = self.make_game()
        deployed = self.deploy(game)
        message = self.bootstrap(game, deployed)
        self.assertIn("no shortcut was changed", message)

    def test_migrated_bootstrap_message(self):
        game = self.make_game()
        deployed = self.deploy(game)
        firstrun.write_config(deployed, {
            "version": 2, "game_dir": str(game),
            "forge": FORGE_REL, "data_dir": None,
            "shortcut": None, "shortcut_copy": None})
        message = self.bootstrap(game, deployed)
        self.assertNotIn("no shortcut was changed", message)
        self.assertIn("no shortcut was wired", message)


class BootstrapFailureLogTests(FixCase):
    """FIX-009 (ADV-004): a bootstrap failure is written to
    the handler log for the game folder before exit 1."""

    def test_foreign_dll_failure_is_logged(self):
        game = self.make_game()
        deployed = self.deploy(game)
        (game / "dxgi.dll").write_bytes(FOREIGN_DLL_BYTES)
        rc, out = self.run_cli_captured(
            ["--game", str(game), "sync"], deployed)
        self.assertEqual(rc, 1, out)
        log = game / "ForgeHandData" / "forgehand.log"
        self.assertTrue(log.exists())
        self.assertIn("another dxgi.dll is already in the "
                      "game folder",
                      log.read_text(encoding="utf-8"))


class BootstrapRaceTests(FixCase):
    """FIX-010 (ADV-003): a fresh run lock held over the
    bootstrap makes the losing sync stand down with exit 3;
    a stale lock does not."""

    def test_fresh_lock_stands_the_bootstrap_down(self):
        game = self.make_game()
        deployed = self.deploy(game)
        lock = RunLock(game / "ForgeHandData")
        lock.acquire()
        try:
            rc, out = self.run_cli_captured(
                ["--game", str(game), "sync"], deployed)
        finally:
            lock.release()
        self.assertEqual(rc, 3, out)
        self.assertIsNone(firstrun.read_config(deployed))

    def test_stale_lock_bootstraps_normally(self):
        game = self.make_game()
        deployed = self.deploy(game)
        data = game / "ForgeHandData"
        data.mkdir(parents=True)
        stale = time.time() - LOCK_STALE_SECONDS - 60
        (data / "forgehand.lock").write_text(
            f"{stale}\n", encoding="ascii", newline="")
        rc, out = self.run_cli_captured(
            ["--game", str(game), "sync"], deployed)
        self.assertEqual(rc, 0, out)
        self.assertIsNotNone(firstrun.read_config(deployed))


class DllRemovalTests(FixCase):
    """FIX-011 (ADV-006): a marker carrying DLL is removed
    whatever its recorded hash; a markerless mismatched one
    is still refused and kept."""

    def test_marker_dll_with_a_new_hash_is_removed(self):
        dll = self.tmp / "dxgi.dll"
        dll.write_bytes(b"a newer ForgeHand dll "
                        + firstrun.DLL_MARKER)
        outcome = firstrun._remove_our_dll(
            dll, hashlib.sha256(b"the old dll").hexdigest())
        self.assertEqual(outcome, "removed")
        self.assertFalse(dll.exists())

    def test_markerless_mismatched_dll_is_refused_and_kept(self):
        dll = self.tmp / "dxgi.dll"
        dll.write_bytes(b"a changed dll with no marker")
        outcome = firstrun._remove_our_dll(
            dll, hashlib.sha256(b"the old dll").hexdigest())
        self.assertIn("left in place", outcome)
        self.assertTrue(dll.exists())


class MovedGameFolderTests(FixCase):
    """FIX-013 (ADV-005): a wholesale moved game folder is
    restamped on the sync path, records and all."""

    def test_moved_folder_records_name_the_new_folder(self):
        game_a, deployed_a = self.first_sync("gameA")
        game_b = self.tmp / "gameB"
        shutil.move(str(game_a), str(game_b))
        deployed_b = game_b / "forgehand"
        rc, out = self.run_cli_captured(
            ["--game", str(game_b), "sync"], deployed_b)
        self.assertEqual(rc, 0, out)
        config = firstrun.read_config(deployed_b)
        self.assertEqual(config["game_dir"], str(game_b))
        self.assertEqual(config["program_dir"], str(deployed_b))
        self.assertEqual(config["dll"], str(game_b / "dxgi.dll"))
        self.assertEqual(config["dll_sha256"],
                         sha256_file(game_b / "dxgi.dll"))
        record = read_cleanup_record(game_b / "ForgeHandData")
        self.assertIsNotNone(record)
        self.assertEqual(record["game_dir"], str(game_b))
        self.assertEqual(record["program_dir"], str(deployed_b))
        self.assertEqual(record["dll_sha256"],
                         config["dll_sha256"])
        self.assertTrue(record["forges"])
        data_b = (game_b / "ForgeHandData").resolve()
        for entry in record["forges"]:
            game_file = Path(entry["game_file"]).resolve()
            self.assertTrue(
                game_file.is_relative_to(game_b.resolve()),
                entry)
            self.assertTrue(
                Path(entry["backup"]).resolve().is_relative_to(
                    data_b), entry)


if __name__ == "__main__":
    unittest.main()
