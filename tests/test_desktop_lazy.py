"""Tests that the desktop folder is resolved lazily by
the first launch bootstrap (FID-105).

firstrun.bootstrap_install used to resolve desktop_dir()
on every call, before it knew whether there was anything
to migrate. On Windows that lookup asks the shell for the
Known Folder location and then reads the registry, and
its result is only ever used by the 1.x migration undo.
A clean install must make no desktop lookup at all, while
a legacy install must still migrate exactly as before.

The clean test reuses the deploy by copy fixture style of
test_bootstrap.py, with both desktop lookups patched to
raise. The legacy test reuses the planted 1.x install
approach of test_bootstrap_migration.py, with the desktop
lookups working.
"""
import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
# so the fixture builders in the other test modules import
# the same way whether the suite runs by discovery or by
# module name
sys.path.insert(0, str(Path(__file__).resolve().parent))

from forgehand import firstrun
from forgehand.cli import main as cli_main
from test_bootstrap import BootstrapCase
from test_bootstrap_migration import BootstrapMigrationCase


def _raise_desktop_lookup():
    raise AssertionError(
        "a desktop folder lookup ran on a clean install")


class CleanInstallDesktopLazyTests(BootstrapCase):
    def test_clean_first_sync_never_resolves_the_desktop(self):
        game = self.make_game()
        vanilla = (game / "dlc_14/DataPC_14_dlc.forge").read_bytes()
        deployed = self.deploy(game)
        self.place_payload(game)
        out = io.StringIO()
        with mock.patch.object(firstrun, "program_dir",
                               lambda: deployed), \
                mock.patch.object(firstrun, "desktop_dir",
                                  _raise_desktop_lookup), \
                mock.patch.object(firstrun,
                                  "public_desktop_dir",
                                  _raise_desktop_lookup), \
                redirect_stdout(out):
            rc = cli_main(["--game", str(game), "sync"])
        self.assertEqual(rc, 0, out.getvalue())
        # the bootstrap and the sync really ran: the install
        # record exists and the payload was applied
        self.assertIsNotNone(firstrun.read_config(deployed))
        self.assertNotEqual(
            (game / "dlc_14/DataPC_14_dlc.forge").read_bytes(),
            vanilla)
        # and no shortcut seam was touched either
        self.assertEqual(self.fake.reads, [])
        self.assertEqual(self.fake.updates, [])


class LegacyInstallDesktopMigrationTests(BootstrapMigrationCase):
    def test_legacy_install_still_migrates(self):
        link, copy_path, _data = self.plant_legacy_install(
            "lnk")
        self.deploy_200()
        # trigger_first_sync patches desktop_dir to the fake
        # desktop and public_desktop_dir already answers None
        # from setUp: the lookups work, and the migration
        # resolves the desktop through them
        rc, out = self.trigger_first_sync()
        self.assertEqual(rc, 0, out)
        self.assertEqual(link.read_bytes(),
                         copy_path.read_bytes())
        self.assertEqual(link.read_bytes(),
                         b"original shortcut bytes")
        self.assertFalse(self.launcher().exists())
        self.assert_version_3_record()
        self.assertEqual(self.forge_file.read_bytes(),
                         self.forge_bytes)


if __name__ == "__main__":
    unittest.main()
