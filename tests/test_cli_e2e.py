"""End to end tests for the forgehand command line, driven
through cli.main with real argument parsing against a fixture
install: the apply command and the usage exits. (The launch
command is gone in the zero setup design: the user launches
the game any way and the dxgi.dll runs the sync, so there is
no ForgeHand launch step left to test here.)

The fixture forge and payloads are the synthetic ones from
test_forgehand. Everything runs in a temporary folder."""
import io
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from forgehand import __version__  # noqa: E402
from forgehand.cli import main  # noqa: E402
from test_forgehand import build_fixture_forge, mod_payload  # noqa: E402

FORGE_REL = "dlc_14/DataPC_14_dlc.forge"


class CliCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-cli-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        self.forge_file = self.game / FORGE_REL
        self.forge_file.parent.mkdir(parents=True)
        build_fixture_forge(self.forge_file)
        self.original_bytes = self.forge_file.read_bytes()
        self.mods = self.tmp / "mods"
        self.mods.mkdir()
        self.data = self.tmp / "data"

    def base_args(self):
        return ["--game", str(self.game), "--forge", FORGE_REL,
                "--data-dir", str(self.data)]

    def run_main(self, argv):
        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out):
            rc = main(argv)
        return rc, out.getvalue()

    def write_mod(self, name, data):
        p = self.mods / name
        p.write_bytes(data)
        return p


class ApplyCommandTests(CliCase):
    def test_apply_exits_zero_and_reports_conflicts(self):
        first = self.write_mod(
            "0001_-_ACVI_Test_A.data",
            mod_payload({111: b"FIRST" * 30}))
        second = self.write_mod(
            "0001.data", mod_payload({111: b"SECOND" * 30}))
        rc, text = self.run_main(
            [*self.base_args(), "apply",
             "--mod", str(first), "--mod", str(second)])
        self.assertEqual(rc, 0)
        self.assertIn(
            "conflict: entry 1 (ACVI_Test_A), resource 111", text)
        self.assertIn("0001.data won (later in load order)", text)
        self.assertNotEqual(self.forge_file.read_bytes(),
                            self.original_bytes)

    def test_apply_failure_exits_one_and_changes_nothing(self):
        mod = self.write_mod("9999_-_NoSuchEntry.data",
                             mod_payload({111: b"X" * 50}))
        rc, text = self.run_main(
            [*self.base_args(), "apply", "--mod", str(mod)])
        self.assertEqual(rc, 1)
        self.assertIn("apply failed:", text)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)


class UsageExitTests(CliCase):
    """argparse exits: --version succeeds out loud, and usage
    errors exit with code 2 before anything runs."""

    def run_expecting_exit(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdout", out), \
                mock.patch.object(sys, "stderr", err):
            with self.assertRaises(SystemExit) as caught:
                main(argv)
        return caught.exception.code, out.getvalue(), err.getvalue()

    def test_version_prints_and_exits_zero(self):
        code, out, _err = self.run_expecting_exit(["--version"])
        self.assertEqual(code, 0)
        self.assertIn(f"forgehand {__version__}", out)

    def test_missing_subcommand_exits_two(self):
        code, _out, err = self.run_expecting_exit(
            ["--game", str(self.game)])
        self.assertEqual(code, 2)
        self.assertIn("usage:", err)

    def test_unknown_flag_exits_two(self):
        code, _out, err = self.run_expecting_exit(["--frobnicate"])
        self.assertEqual(code, 2)
        self.assertIn("usage:", err)

    def test_apply_without_a_mod_exits_two(self):
        code, _out, _err = self.run_expecting_exit(
            [*self.base_args(), "apply"])
        self.assertEqual(code, 2)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)


if __name__ == "__main__":
    unittest.main()
