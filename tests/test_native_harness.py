"""Tests for the native host harness in tests/native/.

The harness compiles the launcher DLL's platform
independent C sources (the record parser, the SHA-256,
the absence stages and the trigger) with the POSIX host
surface and runs them against staged folders. It is the
durable home for the DLL side behaviours the deleted
test_cleanup_sim.py used to pin against a simulation:
unknown bytes skipped and not overwritten, a skipped
forge keeping its backup, the hash checks around the
restore copy, payload preservation during the cleanup,
and the two stage ordering.

These tests need a C compiler. When none is on PATH
they skip, the same way the sample gated tests skip
when their environment variable is unset; on a machine
with cc, clang or gcc they run the harness for real.

They also skip on Windows. The harness is a POSIX host
build: it links the POSIX host surface (fh_os_posix.c),
which needs a POSIX compiler and headers. A Windows
target compiler defines the wide character platform the
DLL itself uses, which the POSIX surface does not
provide, so the harness cannot build there. The Windows
build is covered in CI by the MSVC DLL build and the
rest of the suite; the harness runs on POSIX machines,
including the development machine before every push.
"""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
# so the fixture builders in test_forgehand import the same way
# whether the suite runs by discovery or by module name
sys.path.insert(0, str(Path(__file__).resolve().parent))

ROOT = Path(__file__).resolve().parent.parent
HARNESS_SCRIPT = ROOT / "tests" / "native" / "run_harness.sh"
COMPILER = (shutil.which("cc") or shutil.which("clang")
            or shutil.which("gcc"))
ON_WINDOWS = sys.platform == "win32"
POSIX_SKIP = "the native harness is a POSIX host build and "\
             "cannot build with a Windows target compiler"

FORGE_REL = "dlc_14/DataPC_14_dlc.forge"


def run_harness_script(*args):
    return subprocess.run(
        ["sh", str(HARNESS_SCRIPT), *args],
        capture_output=True, text=True, timeout=900)


@unittest.skipIf(ON_WINDOWS, POSIX_SKIP)
@unittest.skipUnless(COMPILER,
                     "no C compiler (cc, clang or gcc) on PATH")
class NativeHarnessTests(unittest.TestCase):

    def test_the_native_harness_builds_and_passes(self):
        result = run_harness_script()
        self.assertEqual(result.returncode, 0,
                         result.stdout + result.stderr)
        self.assertIn("failures=0", result.stdout)


@unittest.skipIf(ON_WINDOWS, POSIX_SKIP)
@unittest.skipUnless(COMPILER,
                     "no C compiler (cc, clang or gcc) on PATH")
class NativeRecordContractTests(unittest.TestCase):
    """The cross-language record contract: the cleanup
    record the real Python handler writes must be read
    back by the real C parser with the same per forge
    fields. This is the drift net for the contract the
    DLL's removal path stands on."""

    def parse_with_the_dll_parser(self, record_path):
        result = run_harness_script("parse", str(record_path))
        self.assertEqual(result.returncode, 0,
                         result.stdout + result.stderr)
        fields = {}
        for line in result.stdout.splitlines():
            key, sep, value = line.partition("=")
            if sep:
                fields[key] = value
        self.assertEqual(fields.get("parse"), "ok",
                         result.stdout + result.stderr)
        return fields

    def check_record_matches(self, record, fields):
        self.assertEqual(int(fields["version"]), record["version"])
        self.assertEqual(int(fields["count"]), len(record["forges"]))
        for i, entry in enumerate(record["forges"]):
            self.assertEqual(fields[f"forge[{i}].game_file"],
                             entry["game_file"])
            self.assertEqual(fields[f"forge[{i}].backup"],
                             entry["backup"])
            self.assertEqual(fields[f"forge[{i}].vanilla_sha256"],
                             entry["vanilla_sha256"])
            self.assertEqual(fields[f"forge[{i}].applied_sha256"],
                             entry["applied_sha256"])

    def test_the_dll_parser_reads_the_handlers_record(self):
        from test_forgehand import build_fixture_forge, mod_payload
        from forgehand.handler import Handler, read_cleanup_record
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            game = tmp / "game"
            forge_file = game / FORGE_REL
            forge_file.parent.mkdir(parents=True)
            build_fixture_forge(forge_file)
            data = game / "ForgeHandData"
            mods = tmp / "mods"
            mods.mkdir()
            payload = mods / "0001_-_ACVI_Test_A.data"
            payload.write_bytes(mod_payload({111: b"CHANGED" * 20}))
            handler = Handler(game, FORGE_REL, data)
            result = handler.apply([payload])
            self.assertTrue(result.ok, result.message)
            record = read_cleanup_record(data)
            self.assertIsNotNone(record)
            self.assertEqual(len(record["forges"]), 1)
            self.assertNotEqual(
                record["forges"][0]["applied_sha256"], "")
            fields = self.parse_with_the_dll_parser(
                data / "cleanup.json")
            self.check_record_matches(record, fields)
            # After a restore the entry's applied hash is
            # the empty string; the C parser must read that
            # shape back with the same fields too.
            result = Handler(game, FORGE_REL, data).restore()
            self.assertTrue(result.ok, result.message)
            record = read_cleanup_record(data)
            self.assertEqual(record["forges"][0]["applied_sha256"],
                             "")
            fields = self.parse_with_the_dll_parser(
                data / "cleanup.json")
            self.check_record_matches(record, fields)


if __name__ == "__main__":
    unittest.main()
