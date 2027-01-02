"""Tests for the zero setup first launch bootstrap.

Install in 2.0.0 is a plain copy: the release dxgi.dll and
the forgehand folder are placed in the game folder, by hand
or by a Vortex deploy, and nothing is run. On the first
launch the dxgi.dll runs "forgehand.exe --game DIR sync",
and the handler, finding no install record next to the
program, records the install itself from its own location
(firstrun.bootstrap_install, driven by the hook in
cli.main) before the sync runs.

These tests build that deploy by plain copies into a fake
game folder (a real fixture forge from test_forgehand) and
then run the sync through cli.main the way the DLL does,
with firstrun.program_dir pointed at the deployed folder,
the same patching style CliTests in test_setup.py uses.
Nothing here calls bootstrap_install or any setup function
directly: the deploy and the first sync are the whole
surface under test.
"""
import hashlib
import io
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
# so the fixture builders in test_forgehand import the same way
# whether the suite runs by discovery or by module name
sys.path.insert(0, str(Path(__file__).resolve().parent))

from forgehand import firstrun
from forgehand.cli import main as cli_main
from forgehand.handler import read_cleanup_record

FORGE_REL = "dlc_14/DataPC_14_dlc.forge"
DLL_BYTES = b"stand-in dxgi dll bytes ForgeHand/dxgi-proxy"
FOREIGN_DLL_BYTES = b"someone else's dxgi dll, no marker here"


class FakeShortcuts:
    """Stand-in for the firstrun shortcut seams, in case a
    code path under test ever reaches one. A clean first
    launch has no 1.x wiring to undo, so nothing here should
    ever be called; the lists exist so a test can prove that.
    """

    def __init__(self):
        self.reads = []
        self.updates = []

    def read(self, link_path):
        self.reads.append(Path(link_path))
        raise firstrun.SetupError("fake: unknown shortcut")

    def update(self, link_path, **kw):
        self.updates.append(Path(link_path))
        Path(link_path).write_bytes(b"stand-in shortcut")


class BootstrapCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-boot-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.desktop = self.tmp / "desktop"
        self.desktop.mkdir()
        self.fake = FakeShortcuts()
        for name, fn in (("read_shortcut", self.fake.read),
                         ("update_shortcut", self.fake.update)):
            patcher = mock.patch.object(firstrun, name, fn)
            patcher.start()
            self.addCleanup(patcher.stop)
        # The package as the release ships it: a folder
        # holding the dxgi.dll and the forgehand program
        # folder (here a stand-in forgehand.exe marker file),
        # not yet anywhere near a game folder.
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
        """Put ForgeHand into the game folder the way a user
        or Vortex would: plain copies of the package dxgi.dll
        and the package forgehand folder, nothing run, no
        ForgeHand code involved in the copying. Returns the
        deployed program folder."""
        deployed = game / "forgehand"
        shutil.copytree(self.package_program, deployed)
        shutil.copy2(self.package / "dxgi.dll",
                     game / "dxgi.dll")
        return deployed

    def place_payload(self, game):
        from test_forgehand import mod_payload
        mods = game / "ForgeHandData" / "Mods"
        mods.mkdir(parents=True, exist_ok=True)
        payload = mods / "0001_-_ACVI_Test_A.data"
        payload.write_bytes(mod_payload({111: b"CHANGED" * 20}))
        return payload

    def run_cli(self, argv, program):
        with mock.patch.object(firstrun, "program_dir",
                               lambda: program), \
                mock.patch.object(firstrun, "desktop_dir",
                                  lambda: self.desktop):
            return cli_main(argv)

    def run_cli_captured(self, argv, program):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = self.run_cli(argv, program)
        return rc, out.getvalue()

    def first_sync(self):
        """A deployed game folder after one successful first
        launch sync with a payload in place. Returns
        (game, deployed program folder)."""
        game = self.make_game()
        deployed = self.deploy(game)
        self.place_payload(game)
        rc, out = self.run_cli_captured(
            ["--game", str(game), "sync"], deployed)
        self.assertEqual(rc, 0, out)
        return game, deployed


class DeployByCopyTests(BootstrapCase):
    def test_deploy_by_copy_first_sync_bootstraps_and_applies(self):
        game = self.make_game()
        vanilla = (game / FORGE_REL).read_bytes()
        deployed = self.deploy(game)
        self.place_payload(game)
        # nothing has run yet: the deploy alone wrote no
        # record anywhere
        self.assertIsNone(firstrun.read_config(deployed))
        self.assertFalse(
            (game / "ForgeHandData" / "cleanup.json").exists())
        # the sync the dxgi.dll runs on the first launch
        rc, out = self.run_cli_captured(
            ["--game", str(game), "sync"], deployed)
        self.assertEqual(rc, 0, out)
        # the install record sits next to the deployed
        # program, with the fields the contract names
        config = firstrun.read_config(deployed)
        self.assertIsNotNone(config)
        self.assertEqual(config["version"], 3)
        self.assertEqual(config["game_dir"], str(game))
        self.assertEqual(config["forge"], FORGE_REL)
        self.assertIsNone(config["data_dir"])
        self.assertEqual(config["program_dir"], str(deployed))
        self.assertEqual(config["dll"], str(game / "dxgi.dll"))
        self.assertEqual(
            config["dll_sha256"],
            hashlib.sha256(
                (game / "dxgi.dll").read_bytes()).hexdigest())
        self.assertEqual(
            config["dll_sha256"],
            hashlib.sha256(DLL_BYTES).hexdigest())
        self.assertEqual(config["sync_contract"], 2)
        # the data folder is there, with the Mods folder the
        # payload sits in and the backup folder holding the
        # vanilla backup the sync made
        data = game / "ForgeHandData"
        self.assertTrue(data.is_dir())
        self.assertTrue((data / "Mods").is_dir())
        self.assertTrue((data / "backup").is_dir())
        # the cleanup record the DLL absence path reads
        # carries the install fields
        cleanup = read_cleanup_record(data)
        self.assertIsNotNone(cleanup)
        self.assertEqual(cleanup["version"], 2)
        self.assertEqual(cleanup["game_dir"], str(game))
        self.assertEqual(cleanup["data_dir"], str(data))
        self.assertEqual(cleanup["program_dir"], str(deployed))
        self.assertEqual(cleanup["dll"], str(game / "dxgi.dll"))
        self.assertEqual(cleanup["dll_sha256"],
                         config["dll_sha256"])
        self.assertEqual(len(cleanup["forges"]), 1)
        self.assertTrue(
            Path(cleanup["forges"][0]["backup"]).is_file())
        # and the payload placed in Mods was applied to the
        # forge by that same first sync
        self.assertNotEqual((game / FORGE_REL).read_bytes(),
                            vanilla)
        # a clean first launch touches no shortcut seam
        self.assertEqual(self.fake.reads, [])
        self.assertEqual(self.fake.updates, [])

    def test_second_sync_is_a_clean_no_op(self):
        game, deployed = self.first_sync()
        forge_bytes = (game / FORGE_REL).read_bytes()
        config_bytes = firstrun.config_path(
            deployed).read_bytes()
        rc, out = self.run_cli_captured(
            ["--game", str(game), "sync"], deployed)
        self.assertEqual(rc, 0, out)
        self.assertEqual((game / FORGE_REL).read_bytes(),
                         forge_bytes)
        self.assertEqual(
            firstrun.config_path(deployed).read_bytes(),
            config_bytes)


class BootstrapRefusalTests(BootstrapCase):
    def test_bootstrap_refuses_a_foreign_dll(self):
        game = self.make_game()
        vanilla = (game / FORGE_REL).read_bytes()
        deployed = self.deploy(game)
        # the DLL in the game folder is not ForgeHand's: no
        # marker bytes, and no record anywhere names its hash
        (game / "dxgi.dll").write_bytes(FOREIGN_DLL_BYTES)
        rc, out = self.run_cli_captured(
            ["--game", str(game), "sync"], deployed)
        # exit 1 is the game not started side of the DLL
        # contract, never 0 and never the standing down 3
        self.assertEqual(rc, 1, out)
        self.assertIsNone(firstrun.read_config(deployed))
        self.assertFalse(
            (game / "ForgeHandData" / "cleanup.json").exists())
        self.assertEqual((game / FORGE_REL).read_bytes(),
                         vanilla)
        # the foreign file itself is never adopted, changed,
        # or removed
        self.assertEqual((game / "dxgi.dll").read_bytes(),
                         FOREIGN_DLL_BYTES)

    def test_bootstrap_refuses_when_the_dll_is_missing(self):
        game = self.make_game()
        vanilla = (game / FORGE_REL).read_bytes()
        deployed = self.deploy(game)
        (game / "dxgi.dll").unlink()
        rc, out = self.run_cli_captured(
            ["--game", str(game), "sync"], deployed)
        self.assertEqual(rc, 1, out)
        self.assertIsNone(firstrun.read_config(deployed))
        self.assertFalse(
            (game / "ForgeHandData" / "cleanup.json").exists())
        self.assertEqual((game / FORGE_REL).read_bytes(),
                         vanilla)


class NotInPlaceTests(BootstrapCase):
    def test_no_bootstrap_when_the_program_is_not_in_place(self):
        # The program runs from a folder outside the game
        # folder (a package folder, say), with --game naming
        # the game. The sync may proceed as it always has,
        # but the bootstrap must not fire: no record next to
        # that program, and no record in the game folder.
        game = self.make_game()
        program = self.tmp / "elsewhere" / "forgehand"
        program.mkdir(parents=True)
        (program / "forgehand.exe").write_bytes(
            b"stand-in program")
        rc, out = self.run_cli_captured(
            ["--game", str(game), "sync"], program)
        self.assertEqual(rc, 0, out)
        self.assertIsNone(firstrun.read_config(program))
        self.assertFalse((game / "forgehand").exists())
        self.assertEqual(list(game.rglob("forgehand.json")), [])


class RecordedStateTests(BootstrapCase):
    def test_status_without_game_uses_the_bootstrap_record(self):
        game, deployed = self.first_sync()
        # no --game: the folder comes from the record the
        # bootstrap wrote next to the deployed program
        rc, out = self.run_cli_captured(["status"], deployed)
        self.assertEqual(rc, 0, out)
        self.assertIn(str(game), out)


class AlternateSpellingTests(BootstrapCase):
    """The game folder named in a different spelling than
    the one the program's own location resolves to. On
    Windows this is the short 8.3 form of a folder (the
    spelling $env:TEMP carries, RUNNER~1 for the user
    folder) against its long form; here a path through a
    link stands in for it, the same class of difference.
    The bootstrap must still fire: a spelling difference
    is not a different folder. This is the failure the
    first Windows build of the reworked workflow hit,
    where the deployed sync ran, reported no mods, and
    wrote no record at all."""

    def alias_for(self, game):
        alias = self.tmp / "game-alias"
        try:
            alias.symlink_to(game, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create a folder link here")
        return alias

    def test_same_recorded_path_accepts_another_spelling(self):
        game = self.make_game()
        alias = self.alias_for(game)
        self.assertTrue(firstrun._same_recorded_path(
            str(game), str(alias)))
        self.assertTrue(firstrun._same_recorded_path(
            str(alias), str(game)))
        self.assertFalse(firstrun._same_recorded_path(
            str(game), str(self.tmp / "elsewhere")))

    def test_first_sync_bootstraps_through_an_alias(self):
        game = self.make_game()
        vanilla = (game / FORGE_REL).read_bytes()
        deployed = self.deploy(game)
        self.place_payload(game)
        alias = self.alias_for(game)
        rc, out = self.run_cli_captured(
            ["--game", str(alias), "sync"], deployed)
        self.assertEqual(rc, 0, out)
        # the record was written and the payload was
        # applied. The recorded game folder keeps the
        # spelling the caller used; what matters is that
        # it names this folder, which the canonical
        # comparison proves.
        config = firstrun.read_config(deployed)
        self.assertIsNotNone(config)
        self.assertTrue(firstrun._same_recorded_path(
            config["game_dir"], str(game)))
        self.assertNotEqual((game / FORGE_REL).read_bytes(),
                            vanilla)


if __name__ == "__main__":
    unittest.main()
