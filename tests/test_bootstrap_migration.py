"""Tests for the 1.x migration running from the 2.0.0 first
launch bootstrap.

Versions 1.x wired the game's desktop shortcut at a
launcher script (ForgeHandLaunch.vbs) in the game folder.
The 2.0.0 rebuild has no setup command: the user deploys
the files by copy (the forgehand program folder plus the
marked dxgi.dll into the game folder) and the first game
launch runs the handler sync, which is the trigger the
dxgi.dll itself uses (forgehand.exe --game DIR sync, see
fh_cleanup.c). Finding no version 3 install record, that
sync bootstraps from the program's own location first, and
the bootstrap has to undo the 1.x wiring on the way: the
game's original shortcut back byte for byte from the copy
the 1.x install kept in the data folder, and the launcher
file deleted. A 1.3.0 install that the bootstrap cannot
migrate must not be stranded half done.

Everything runs in temporary folders. The 1.x state is
planted the way the MigrationTests in test_setup.py plant
it (a legacy cleanup record with shortcut fields, the kept
shortcut copy in the data folder, the launcher file in the
game folder, and the wired shortcut on a fake desktop),
because that planting is the record of what a real 1.x
install leaves behind. The shortcut seams are stand-ins,
as in test_setup.py, because the real ones only work on
Windows. The forge is the synthetic fixture from
test_forgehand, so the sync that follows the bootstrap
runs for real and must leave the forge untouched when
there are no mods.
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
from forgehand.handler import read_cleanup_record, write_cleanup_record
from test_forgehand import build_fixture_forge
from test_setup import FakeShortcuts, ORIGINAL_PROPS

FORGE_REL = "dlc_14/DataPC_14_dlc.forge"
GAME_LINK_NAME = firstrun.GAME_SHORTCUT_STEM + ".lnk"
GAME_URL_NAME = firstrun.GAME_SHORTCUT_STEM + ".url"
DLL_BYTES = b"stand-in dxgi dll bytes ForgeHand/dxgi-proxy"


class BootstrapMigrationCase(unittest.TestCase):
    # The bytes of the byte for byte copy of an internet
    # shortcut a 1.x install kept, in the system ANSI code
    # page: the accented letter in the icon path is the
    # single byte 0xE9, which is not valid UTF-8, so a
    # restore rebuilt from decoded text would put back a
    # damaged file and only the kept copy can prove the
    # restore byte exact. Same bytes as SetupCase in
    # test_setup.py.
    LEGACY_URL_BYTES = (
        b"[InternetShortcut]\r\n"
        b"URL=uplay://launch/1875/0\r\n"
        b"IconFile=C:\\Icons\\caf\xe9.ico\r\n"
        b"IconIndex=0\r\n")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(
            prefix="forgehand-bootstrap-migration-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # The folder the 1.x program ran from, holding the
        # version 2 config a 1.x install wrote next to the
        # program (the same base the MigrationTests plant
        # into). The deployed 2.0.0 program folder is a
        # different folder: game/forgehand, built by
        # deploy_200 below.
        self.old_base = self.tmp / "program"
        self.old_base.mkdir()
        self.desktop = self.tmp / "desktop"
        self.desktop.mkdir()
        self.game = self.tmp / "game"
        self.forge_file = self.game / FORGE_REL
        self.forge_file.parent.mkdir(parents=True)
        build_fixture_forge(self.forge_file)
        self.forge_bytes = self.forge_file.read_bytes()
        self.fake = FakeShortcuts()
        for name, fn in (("read_shortcut", self.fake.read),
                         ("update_shortcut", self.fake.update)):
            patcher = mock.patch.object(firstrun, name, fn)
            patcher.start()
            self.addCleanup(patcher.stop)
        # No Public desktop in these tests: the wired
        # shortcut sits on the user's own desktop, so the
        # restore has exactly one place to look.
        patcher = mock.patch.object(
            firstrun, "public_desktop_dir", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    # ---------- fixture builders ----------

    @property
    def deployed(self):
        """The deployed 2.0.0 program folder, in the game
        folder."""
        return self.game / "forgehand"

    @property
    def game_link(self):
        return self.desktop / GAME_LINK_NAME

    def launcher(self):
        return self.game / firstrun.LAUNCHER_NAME

    def plant_legacy_install(self, kind="lnk"):
        """Plant the state a 1.x install leaves behind,
        the way plant_legacy_install in test_setup.py does:
        a version 2 config next to the old program, the
        launcher file in the game folder, the game's
        shortcut on the desktop wired at the launcher, and
        the byte for byte copy of the original shortcut
        plus a cleanup record carrying the shortcut fields
        in the data folder. Returns (link, copy_path,
        data)."""
        data = self.game / "ForgeHandData"
        data.mkdir(parents=True, exist_ok=True)
        launcher = self.launcher()
        launcher.write_bytes(
            ("' " + firstrun.LAUNCHER_MARKER + "\r\n")
            .encode("utf-16"))
        link = self.game_link
        self.fake.plant(
            link,
            target=r"C:\Windows\System32\wscript.exe",
            arguments=f'"{launcher}"',
            working_dir=str(self.game),
            icon_location=ORIGINAL_PROPS["icon_location"],
            description=ORIGINAL_PROPS["description"])
        if kind == "url":
            copy_path = data / "shortcut-original.url"
            copy_path.write_bytes(self.LEGACY_URL_BYTES)
            record = {"file": GAME_LINK_NAME, "kind": "url",
                      "original_file": GAME_URL_NAME,
                      "original_text":
                          self.LEGACY_URL_BYTES.decode(
                              "utf-8", errors="replace"),
                      "original_url": "uplay://launch/1875/0"}
            cleanup = {
                "version": 1, "game_dir": str(self.game),
                "data_dir": str(data),
                "launcher": str(launcher),
                "desktop": str(self.desktop),
                "shortcut_kind": "url",
                "shortcut_file": GAME_LINK_NAME,
                "shortcut_original_file": GAME_URL_NAME,
                "shortcut_copy": str(copy_path),
                "shortcut_text": record["original_text"],
                "shortcut_sha256": hashlib.sha256(
                    self.LEGACY_URL_BYTES).hexdigest(),
                "launch_url": "uplay://launch/1875/0",
                "forges": []}
        else:
            copy_path = data / "shortcut-original.lnk"
            copy_path.write_bytes(b"original shortcut bytes")
            record = {"file": GAME_LINK_NAME, "kind": "lnk",
                      "original": dict(ORIGINAL_PROPS)}
            cleanup = {
                "version": 1, "game_dir": str(self.game),
                "data_dir": str(data),
                "launcher": str(launcher),
                "desktop": str(self.desktop),
                "shortcut_kind": "lnk",
                "shortcut_file": GAME_LINK_NAME,
                "shortcut_original_file": GAME_LINK_NAME,
                "shortcut_copy": str(copy_path),
                "shortcut_target": ORIGINAL_PROPS["target"],
                "shortcut_arguments":
                    ORIGINAL_PROPS["arguments"],
                "shortcut_working_dir":
                    ORIGINAL_PROPS["working_dir"],
                "shortcut_icon":
                    ORIGINAL_PROPS["icon_location"],
                "shortcut_description":
                    ORIGINAL_PROPS["description"],
                "shortcut_sha256": hashlib.sha256(
                    b"original shortcut bytes").hexdigest(),
                "launch_url": firstrun.GAME_LAUNCH_URL,
                "forges": []}
        firstrun.write_config(self.old_base, {
            "version": 2, "game_dir": str(self.game),
            "forge": FORGE_REL, "data_dir": None,
            "launcher": str(launcher), "shortcut": record,
            "shortcut_copy": str(copy_path)})
        write_cleanup_record(data, cleanup)
        return link, copy_path, data

    def deploy_200(self):
        """Deploy the 2.0.0 files by copy, the way a user
        or a Vortex deploy does: a release staging folder
        holding the forgehand program folder and the marked
        dxgi.dll, copied into the game folder. No ForgeHand
        command takes part in the deploy. Returns the
        deployed program folder."""
        staging = self.tmp / "release"
        staged_program = staging / "forgehand"
        staged_program.mkdir(parents=True)
        (staged_program / "forgehand.exe").write_bytes(
            b"stand-in program 2.0.0")
        (staging / "dxgi.dll").write_bytes(DLL_BYTES)
        shutil.copytree(staged_program, self.deployed,
                        dirs_exist_ok=True)
        shutil.copy2(staging / "dxgi.dll",
                     self.game / "dxgi.dll")
        return self.deployed

    def trigger_first_sync(self):
        """Trigger the bootstrap the way the DLL triggers
        the first sync: the handler run as --game DIR sync,
        with the program folder being the deployed one in
        the game folder and the desktop being the fake one.
        Returns (exit code, printed output)."""
        out = io.StringIO()
        with mock.patch.object(
                firstrun, "program_dir",
                return_value=self.deployed), \
                mock.patch.object(
                    firstrun, "desktop_dir",
                    return_value=self.desktop), \
                redirect_stdout(out):
            rc = cli_main(["--game", str(self.game), "sync"])
        return rc, out.getvalue()

    def assert_version_3_record(self):
        config = firstrun.read_config(self.deployed)
        self.assertIsNotNone(config)
        self.assertEqual(config["version"], 3)
        self.assertEqual(config["game_dir"], str(self.game))
        self.assertEqual(config["forge"], FORGE_REL)
        self.assertEqual(config["program_dir"],
                         str(self.deployed))
        self.assertEqual(config["dll"],
                         str(self.game / "dxgi.dll"))
        self.assertEqual(
            config["dll_sha256"],
            hashlib.sha256(DLL_BYTES).hexdigest())
        self.assertEqual(config["sync_contract"], 2)
        self.assertNotIn("shortcut", config)
        self.assertNotIn("launcher", config)
        cleanup = read_cleanup_record(
            self.game / "ForgeHandData")
        self.assertIsNotNone(cleanup)
        self.assertEqual(cleanup["dll_sha256"],
                         config["dll_sha256"])
        self.assertNotIn("shortcut_file", cleanup)
        self.assertNotIn("launcher", cleanup)
        return config


class BootstrapMigrationTests(BootstrapMigrationCase):

    def test_lnk_shortcut_restored_byte_for_byte(self):
        link, copy_path, _data = self.plant_legacy_install(
            "lnk")
        self.deploy_200()
        rc, _out = self.trigger_first_sync()
        self.assertEqual(rc, 0)
        # the wired .lnk is the original again, byte for
        # byte from the kept copy, and the launcher file
        # the wiring pointed at is gone
        self.assertEqual(link.read_bytes(),
                         copy_path.read_bytes())
        self.assertEqual(link.read_bytes(),
                         b"original shortcut bytes")
        self.assertFalse(self.launcher().exists())
        # the deployed DLL is still in place and a version
        # 3 record was written for the deployed install
        self.assertEqual((self.game / "dxgi.dll").read_bytes(),
                         DLL_BYTES)
        self.assert_version_3_record()
        # the sync that followed the bootstrap had no mods
        # to apply, so the forge is untouched
        self.assertEqual(self.forge_file.read_bytes(),
                         self.forge_bytes)

    def test_ansi_url_shortcut_restored_from_kept_copy(self):
        _link, copy_path, _data = self.plant_legacy_install(
            "url")
        self.deploy_200()
        rc, _out = self.trigger_first_sync()
        self.assertEqual(rc, 0)
        # the wired .lnk is gone and the original internet
        # shortcut is back under its own name, byte for byte
        url_path = self.desktop / GAME_URL_NAME
        self.assertFalse(self.game_link.exists())
        self.assertTrue(url_path.exists())
        self.assertEqual(url_path.read_bytes(),
                         copy_path.read_bytes())
        self.assertEqual(url_path.read_bytes(),
                         self.LEGACY_URL_BYTES)
        # and it really is the kept copy, not the recorded
        # text: the recorded text went through a decode
        # that replaces the ANSI byte 0xE9, so rebuilding
        # from it would not produce these bytes
        record = firstrun.read_config(
            self.old_base)["shortcut"]
        self.assertNotEqual(
            url_path.read_bytes(),
            record["original_text"].encode("utf-8"))
        self.assertFalse(self.launcher().exists())
        self.assert_version_3_record()
        self.assertEqual(self.forge_file.read_bytes(),
                         self.forge_bytes)

    def test_migration_from_the_cleanup_record_alone(self):
        # The 1.x config is gone from everywhere near the
        # deployed program (the old program folder was
        # deleted, and the deploy brought no config with
        # it): the cleanup record in the data folder, with
        # its shortcut fields and the kept copy beside it,
        # is the only record of the wiring, and the
        # migration still works from it alone.
        link, copy_path, _data = self.plant_legacy_install(
            "lnk")
        firstrun.config_path(self.old_base).unlink()
        self.deploy_200()
        self.assertIsNone(firstrun.read_config(self.deployed))
        rc, _out = self.trigger_first_sync()
        self.assertEqual(rc, 0)
        self.assertEqual(link.read_bytes(),
                         copy_path.read_bytes())
        self.assertFalse(self.launcher().exists())
        self.assert_version_3_record()
        self.assertEqual(self.forge_file.read_bytes(),
                         self.forge_bytes)

    def test_migration_stops_when_kept_copy_is_missing(self):
        # The shortcut is still wired but the kept copy of
        # the original is gone: the bootstrap fails, and
        # nothing is half migrated. No version 3 record,
        # the cleanup record still carries the shortcut
        # fields it started with, the forge is untouched,
        # the launcher is still present, and the wired
        # shortcut is exactly as it was.
        link, copy_path, data = self.plant_legacy_install(
            "lnk")
        cleanup_before = read_cleanup_record(data)
        wired_bytes = link.read_bytes()
        copy_path.unlink()
        self.deploy_200()
        rc, out = self.trigger_first_sync()
        self.assertEqual(rc, 1)
        self.assertIn("cannot be put back", out)
        self.assertFalse(
            firstrun.config_path(self.deployed).exists())
        self.assertEqual(read_cleanup_record(data),
                         cleanup_before)
        self.assertEqual(
            read_cleanup_record(data)["shortcut_file"],
            GAME_LINK_NAME)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.forge_bytes)
        self.assertTrue(self.launcher().exists())
        self.assertEqual(link.read_bytes(), wired_bytes)
        self.assertEqual(
            self.fake.props[str(link)]["target"],
            r"C:\Windows\System32\wscript.exe")
        # the deployed files themselves are not the
        # bootstrap's to remove on a failure: they stay
        # where the deploy put them, so the next launch
        # can try the migration again
        self.assertEqual((self.game / "dxgi.dll").read_bytes(),
                         DLL_BYTES)
        self.assertTrue(
            (self.deployed / "forgehand.exe").exists())

    def test_second_sync_is_a_no_op_after_migration(self):
        link, _copy, _data = self.plant_legacy_install("lnk")
        self.deploy_200()
        rc, _out = self.trigger_first_sync()
        self.assertEqual(rc, 0)
        self.assertFalse(self.launcher().exists())
        restored_bytes = link.read_bytes()
        config_bytes = firstrun.config_path(
            self.deployed).read_bytes()
        reads_after_first = len(self.fake.reads)
        updates_after_first = len(self.fake.updates)
        rc, _out = self.trigger_first_sync()
        self.assertEqual(rc, 0)
        # the migrated shortcut is not touched again: same
        # bytes, and the shortcut seams were not even read
        # a second time
        self.assertEqual(link.read_bytes(), restored_bytes)
        self.assertEqual(len(self.fake.reads),
                         reads_after_first)
        self.assertEqual(len(self.fake.updates),
                         updates_after_first)
        # the record stays the version 3 record the first
        # sync wrote, and the forge is still untouched
        self.assertEqual(
            firstrun.config_path(self.deployed).read_bytes(),
            config_bytes)
        self.assert_version_3_record()
        self.assertEqual(self.forge_file.read_bytes(),
                         self.forge_bytes)

    def test_migration_when_the_legacy_config_is_carried_over(self):
        # Extra case beyond the five asked for, planted
        # because it is a real install shape: the 1.x
        # setup also wrote its version 2 config into the
        # installed program folder in the game folder, and
        # a deploy by copy over that folder (the normal
        # Windows copy, which merges folders) leaves the
        # old config in place in the deployed folder. The
        # first sync still has to migrate that install, not
        # treat the mere presence of a config file as a
        # finished 2.0.0 install.
        link, copy_path, _data = self.plant_legacy_install(
            "lnk")
        self.deploy_200()
        shutil.copy2(firstrun.config_path(self.old_base),
                     firstrun.config_path(self.deployed))
        rc, _out = self.trigger_first_sync()
        self.assertEqual(rc, 0)
        self.assertEqual(link.read_bytes(),
                         copy_path.read_bytes())
        self.assertFalse(self.launcher().exists())
        self.assert_version_3_record()


if __name__ == "__main__":
    unittest.main()
