"""Gapfill tests for two narrow states the cross review
flagged as unpinned (XRV-003 and XRV-004 in
research/AUDIT_LOG_ZEROSETUP.md).

XRV-003: the setup, unsetup, and launch commands were
removed in the zero setup rebuild, but no test pinned that
the words themselves are rejected, so a reintroduced
subcommand would not have failed the suite on that fact
alone.

XRV-004: the missing DLL refusal was only pinned before
the first sync, when no record exists and the bootstrap
refusal is what fires. The combination of a missing DLL on
a rerun after a record already exists was not pinned.

The fixture style is the deploy by copy style of
test_bootstrap.py: a marked stand-in dxgi.dll plus the
forgehand folder are copied into a stand-in game folder,
and the CLI sync is run the way the DLL would run it.
"""
import hashlib
import io
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from forgehand import firstrun
from forgehand.handler import read_cleanup_record
from test_bootstrap import BootstrapCase, DLL_BYTES


class RemovedCommandTests(BootstrapCase):
    """Each removed command word is rejected by argparse
    with a usage error, exit code 2, before anything runs:
    no install record is written and nothing in the game
    folder changes."""

    def run_command_expecting_usage_error(self, argv, program):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            with self.assertRaises(SystemExit) as caught:
                self.run_cli(argv, program)
        return caught.exception.code, out.getvalue(), err.getvalue()

    def check_removed_command(self, word):
        game = self.make_game()
        vanilla = (game / "dlc_14/DataPC_14_dlc.forge").read_bytes()
        deployed = self.deploy(game)
        code, _out, err = \
            self.run_command_expecting_usage_error(
                ["--game", str(game), word], deployed)
        self.assertEqual(code, 2)
        self.assertIn("usage:", err)
        self.assertIn("invalid choice", err)
        # the rejection happens before anything runs
        self.assertIsNone(firstrun.read_config(deployed))
        self.assertFalse(
            (game / "ForgeHandData" / "cleanup.json").exists())
        self.assertEqual(
            (game / "dlc_14/DataPC_14_dlc.forge").read_bytes(),
            vanilla)

    def test_setup_command_is_rejected(self):
        self.check_removed_command("setup")

    def test_unsetup_command_is_rejected(self):
        self.check_removed_command("unsetup")

    def test_launch_command_is_rejected(self):
        self.check_removed_command("launch")


class DllMissingOnRerunTests(BootstrapCase):
    def test_sync_with_a_record_and_no_dll_still_syncs(self):
        """Pin: a hand run sync after a record exists, with
        dxgi.dll deleted from the game folder, succeeds
        (exit 0) and changes nothing about the install
        record: the config bytes stay as they were, the
        cleanup record still names the DLL and the hash of
        the DLL bytes that were there at first sync, the
        forge bytes stay as the first sync left them, and
        the missing DLL is not recreated.

        Why this is the designed behavior and acceptable:
        with a version 3 record present next to the program,
        cli.main does not run the bootstrap (the bootstrap is
        the first launch path only, gated on there being no
        current record), and firstrun.restamp_for_moved_game
        does nothing when the recorded game folder is the
        folder named now, so no DLL check and no DLL hash
        recompute happens on this path at all. That is fine
        because the DLL is the launch trigger: in real use a
        sync only runs because the DLL in the game folder
        loaded and ran it, so a missing DLL means no launch
        and no sync to check. A hand run sync with the record
        present does not need the DLL, it only needs the
        record, and it must not rewrite the record from a
        file that is not there.
        """
        game, deployed = self.first_sync()
        forge_bytes = (game / "dlc_14/DataPC_14_dlc.forge").read_bytes()
        config_bytes = firstrun.config_path(deployed).read_bytes()
        data = game / "ForgeHandData"
        cleanup_before = read_cleanup_record(data)
        self.assertIsNotNone(cleanup_before)
        self.assertEqual(
            cleanup_before["dll_sha256"],
            hashlib.sha256(DLL_BYTES).hexdigest())

        (game / "dxgi.dll").unlink()
        self.assertFalse((game / "dxgi.dll").exists())

        rc, out = self.run_cli_captured(
            ["--game", str(game), "sync"], deployed)
        self.assertEqual(rc, 0, out)

        # the sync was a clean no op: forge and config are
        # byte for byte what the first sync left
        self.assertEqual(
            (game / "dlc_14/DataPC_14_dlc.forge").read_bytes(),
            forge_bytes)
        self.assertEqual(
            firstrun.config_path(deployed).read_bytes(),
            config_bytes)
        # the cleanup record was not rewritten with a hash
        # of a missing file: it still names the DLL and the
        # hash recorded at first sync
        cleanup = read_cleanup_record(data)
        self.assertIsNotNone(cleanup)
        self.assertEqual(cleanup["dll"], str(game / "dxgi.dll"))
        self.assertEqual(
            cleanup["dll_sha256"],
            hashlib.sha256(DLL_BYTES).hexdigest())
        self.assertEqual(cleanup["dll_sha256"],
                         cleanup_before["dll_sha256"])
        # and the sync did not recreate the DLL
        self.assertFalse((game / "dxgi.dll").exists())


if __name__ == "__main__":
    unittest.main()
