"""Tests closing the seven mutation escapes MUT-205,
MUT-208, MUT-209, MUT-210, MUT-103, MUT-106 and MUT-107.

Each class pins one behavior the earlier suite could not
distinguish from its broken variant, either because the
honest path produced the same visible result (a hash check
on a write that never goes wrong) or because the platform
hides the difference (Linux unlinks read-only files and
removes read-only trees where Windows refuses). Where the
platform hides the difference, the test pins the mechanism
instead of the outcome: the exact call the production code
is supposed to make, patched at the same seam the other
tests in this suite use.

The fixtures follow tests/test_fixpass.py: a fake game
folder with a fixture forge, the program folder and a
marked dxgi.dll copied in by hand, and the CLI driven the
way the DLL drives it.
"""
import io
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from forgehand import firstrun
from forgehand import handler as handler_module
from forgehand.cli import main as cli_main
from forgehand.handler import RunLock, read_cleanup_record

FORGE_REL = "dlc_14/DataPC_14_dlc.forge"
DLL_BYTES = b"stand-in dxgi dll bytes ForgeHand/dxgi-proxy"
FOREIGN_DLL_BYTES = b"someone else's dxgi dll, no marker here"


class GapCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-gap-"))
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


class ShortcutRestoreHashCheckTests(GapCase):
    """MUT-205: _write_verified_copy must refuse a restored
    shortcut whose landed bytes do not match the kept copy,
    and leave the destination exactly as it was."""

    def test_mismatched_restored_copy_raises_and_keeps_dest(self):
        kept = self.tmp / "kept-copy"
        kept_bytes = b"the original shortcut bytes, kept by 1.x"
        kept.write_bytes(kept_bytes)
        dest = self.tmp / "game.lnk"
        dest_bytes = b"the wired shortcut bytes now on the desktop"
        dest.write_bytes(dest_bytes)

        real_sha256 = firstrun.sha256_file

        def lying_sha256(path):
            # The copy that lands beside the destination
            # hashes as something else entirely, as if the
            # write had landed different bytes than the kept
            # copy holds. Every other path hashes honestly.
            if Path(path).name.endswith(".forgehand-new"):
                return "0" * 64
            return real_sha256(path)

        with mock.patch.object(firstrun, "sha256_file",
                               lying_sha256):
            with self.assertRaises(firstrun.SetupError):
                firstrun._write_verified_copy(kept, dest)
        self.assertEqual(dest.read_bytes(), dest_bytes)
        self.assertFalse(
            dest.with_name(dest.name + ".forgehand-new").exists())


class MovedFolderForeignDllTests(GapCase):
    """MUT-208: restamp_for_moved_game must refuse a foreign
    DLL in the moved folder. The records still name the old
    folder afterwards: nothing restamped, nothing adopted."""

    def test_moved_folder_with_a_foreign_dll_is_refused(self):
        game_a, deployed_a = self.first_sync("gameA")
        game_b = self.tmp / "gameB"
        shutil.move(str(game_a), str(game_b))
        deployed_b = game_b / "forgehand"
        (game_b / "dxgi.dll").write_bytes(FOREIGN_DLL_BYTES)

        rc, out = self.run_cli_captured(
            ["--game", str(game_b), "sync"], deployed_b)

        self.assertNotEqual(rc, 0, out)
        self.assertIn("another dxgi.dll is already in the "
                      "game folder", out)
        # the foreign DLL is still there, untouched and
        # unadopted
        self.assertEqual((game_b / "dxgi.dll").read_bytes(),
                         FOREIGN_DLL_BYTES)
        # the config still names folder A
        config = firstrun.read_config(deployed_b)
        self.assertEqual(config["game_dir"], str(game_a))
        self.assertEqual(config["program_dir"], str(deployed_a))
        self.assertEqual(config["dll"], str(game_a / "dxgi.dll"))
        # the cleanup record still names folder A too
        record = read_cleanup_record(game_b / "ForgeHandData")
        self.assertIsNotNone(record)
        self.assertEqual(record["game_dir"], str(game_a))
        self.assertEqual(record["program_dir"], str(deployed_a))
        self.assertEqual(record["dll"], str(game_a / "dxgi.dll"))


class RunLockReleaseClearingTests(GapCase):
    """MUT-209: RunLock.release must clear the lock file's
    read-only flag before unlinking it. On Linux the unlink
    succeeds either way, so this pins the mechanism:
    handler.clear_readonly, the module level function
    RunLock._remove_lock_file calls with the lock path, and
    release reaches the file only through that helper."""

    def test_release_clears_readonly_on_the_lock_path(self):
        lock = RunLock(self.tmp / "data")
        lock.acquire()
        with mock.patch.object(handler_module,
                               "clear_readonly") as clr:
            lock.release()
        self.assertIn(mock.call(lock.path), clr.call_args_list)
        self.assertFalse(lock.path.exists())


class RmtreeOnexcCallSiteTests(GapCase):
    """MUT-210: the removal routes must remove trees through
    firstrun._rmtree, which passes the read-only clearing
    onexc handler to shutil.rmtree. The existing direct test
    of _rmtree_onexc cannot tell whether the call sites still
    pass the handler, so this patches shutil.rmtree in
    firstrun's namespace and inspects what the two removal
    routes actually hand it."""

    def assert_rmtree_got_onexc(self, fake_rmtree):
        self.assertTrue(fake_rmtree.call_args_list,
                        "shutil.rmtree was never called")
        for call in fake_rmtree.call_args_list:
            self.assertIs(call.kwargs.get("onexc"),
                          firstrun._rmtree_onexc, call)

    def test_remove_install_state_passes_the_onexc_handler(self):
        game = self.make_game()
        data = game / "ForgeHandData"
        (data / "backup").mkdir(parents=True)
        (data / "backup" / "one.vanilla").write_bytes(b"backup")
        (data / "Mods").mkdir()
        (data / "Mods" / "keep.data").write_bytes(b"payload")
        with mock.patch.object(firstrun.shutil, "rmtree") as fake:
            notes = firstrun.remove_install_state(game, str(data))
        self.assertTrue(notes)
        self.assert_rmtree_got_onexc(fake)

    def test_remove_game_program_folder_passes_the_onexc_handler(self):
        game = self.make_game()
        program = game / "forgehand"
        program.mkdir()
        (program / "forgehand.exe").write_bytes(b"program")
        with mock.patch.object(firstrun.shutil, "rmtree") as fake:
            removed = firstrun.remove_game_program_folder(
                game, self.tmp / "elsewhere")
        self.assertTrue(removed)
        self.assert_rmtree_got_onexc(fake)


class BootstrapFolderCreationTests(GapCase):
    """MUT-103: the bootstrap itself must create the data
    folder and its Mods folder. Every sync based test masks
    a bootstrap that skips this, because the sync creates
    the Mods folder on its own, so this calls
    bootstrap_install directly, with no sync anywhere, and
    checks the folders the bootstrap leaves behind. No
    payload is placed: placing one would create the Mods
    folder from the test side and mask the same gap."""

    def test_bootstrap_alone_creates_the_data_folders(self):
        game = self.make_game()
        deployed = self.deploy(game)
        self.assertFalse((game / "ForgeHandData").exists())
        result = firstrun.bootstrap_install(
            game, FORGE_REL, None, deployed, self.desktop)
        self.assertTrue(result.ok, result.message)
        data = game / "ForgeHandData"
        self.assertTrue(data.is_dir())
        self.assertTrue((data / "Mods").is_dir())
        self.assertTrue((data / "backup").is_dir())


class BootstrapInPlaceRefusalTests(GapCase):
    """MUT-106: bootstrap_install itself must refuse a
    program base that is not the forgehand folder inside
    the game folder. The CLI has its own in place gate in
    front of the bootstrap, which masks a missing firstrun
    level check in every CLI driven test, so this calls
    bootstrap_install directly with the package folder as
    the base: a real forgehand folder, but not the one
    inside this game folder."""

    def test_bootstrap_refuses_a_base_outside_the_game_folder(self):
        game = self.make_game()
        deployed = self.deploy(game)
        outside = self.package_program
        result = firstrun.bootstrap_install(
            game, FORGE_REL, None, outside, self.desktop)
        self.assertFalse(result.ok, result.message)
        self.assertIn("not in place", result.message)
        # nothing was recorded anywhere: no config next to
        # either program folder, and no data folder created
        self.assertIsNone(firstrun.read_config(deployed))
        self.assertIsNone(firstrun.read_config(outside))
        self.assertFalse((game / "ForgeHandData").exists())


class StatusWritesNothingTests(GapCase):
    """MUT-107: the CLI bootstrap trigger fires on the sync
    path only (the FID-001 ruling). A status run with no
    record and the program in place is a pure report: it
    writes no config next to the program and creates no
    cleanup record, and the whole game folder tree is byte
    for byte what it was before the run."""

    def snapshot(self, game):
        snap = {}
        for path in sorted(game.rglob("*")):
            rel = str(path.relative_to(game))
            snap[rel] = None if path.is_dir() \
                else path.read_bytes()
        return snap

    def test_status_with_no_record_writes_nothing(self):
        game = self.make_game()
        deployed = self.deploy(game)
        self.assertIsNone(firstrun.read_config(deployed))
        before = self.snapshot(game)
        rc, out = self.run_cli_captured(
            ["--game", str(game), "status"], deployed)
        self.assertEqual(rc, 0, out)
        self.assertIsNone(firstrun.read_config(deployed))
        self.assertIsNone(read_cleanup_record(
            game / "ForgeHandData"))
        self.assertFalse(
            (game / "ForgeHandData" / "cleanup.json").exists())
        self.assertEqual(self.snapshot(game), before)


if __name__ == "__main__":
    unittest.main()
