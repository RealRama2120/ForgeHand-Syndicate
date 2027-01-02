"""Synthetic-fixture tests for forgeprobe. These prove generic file
inspection only - NOT real .forge parsing. Runnable with unittest or pytest."""
import hashlib
import io
import json
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from forgeprobe import cli as probe_cli
from forgeprobe import forge as forge_module
from forgeprobe.cli import main as cli_main
from forgeprobe.forge import ForgeError
from forgeprobe.probe import ProbeError, probe  # noqa: E402
from test_forge import build_forge  # noqa: E402


class TestProbe(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)

    def test_known_bytes(self):
        data = b"FORGEPROBE-SYNTHETIC" + bytes(range(256)) * 4
        f = self.dir / "DataPC_synthetic.forge"
        f.write_bytes(data)
        r = probe(f)
        self.assertEqual(r.size, len(data))
        self.assertEqual(r.sha256, hashlib.sha256(data).hexdigest())
        self.assertTrue(r.header_ascii.startswith("FORGEPROBE-SYNTHETIC"))
        self.assertEqual(len(r.u32le_header), 16)

    def test_empty_file(self):
        f = self.dir / "empty.forge"
        f.write_bytes(b"")
        r = probe(f)
        self.assertEqual(r.size, 0)
        self.assertTrue(r.looks_empty)
        self.assertEqual(r.u32le_header, [])

    def test_missing_and_directory(self):
        with self.assertRaises(ProbeError):
            probe(self.dir / "nope.forge")
        with self.assertRaises(ProbeError):
            probe(self.dir)

    def test_source_file_unchanged(self):
        f = self.dir / "a.forge"
        f.write_bytes(b"x" * 100_000)
        before = hashlib.sha256(f.read_bytes()).hexdigest()
        probe(f)
        self.assertEqual(hashlib.sha256(f.read_bytes()).hexdigest(), before)

    def test_cli_tolerates_a_stream_without_reconfigure(self):
        # The CLI reconfigures its console streams to UTF-8
        # before printing (a Windows console code page cannot
        # represent every character a path can contain), and
        # a captured stream with no reconfigure method must be
        # skipped, not crash the run.
        class BareStream:
            def __init__(self):
                self.chunks = []

            def write(self, text):
                self.chunks.append(text)
                return len(text)

            def flush(self):
                pass

        f = self.dir / "a.forge"
        f.write_bytes(b"data")
        fake = BareStream()
        with mock.patch.object(sys, "stdout", fake):
            rc = cli_main(["inspect", str(f)])
        self.assertEqual(rc, 0)
        self.assertIn("size:", "".join(fake.chunks))


class _FakeForge:
    """Stand-in for Forge with scripted entry behavior."""

    def __init__(self, entries, extract_error=None, verify_error=None):
        self.entries = entries
        self._extract_error = extract_error
        self._verify_error = verify_error

    def extract_entry(self, entry):
        if self._extract_error is not None:
            raise self._extract_error
        return b"payload"

    def verify_entry(self, entry):
        if self._verify_error is not None:
            raise self._verify_error
        return "stock"


class TestCliErrorHandling(unittest.TestCase):
    """The extract and verify commands report failures in the
    documented shape (a JSON object with ok false and an error
    message, plus a nonzero exit code) instead of tracebacks."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.entries = [types.SimpleNamespace(number=0, name="One"),
                        types.SimpleNamespace(number=1, name="Two")]

    def run_cmd(self, func, args, fake):
        out = io.StringIO()
        with mock.patch.object(
                forge_module.Forge, "open",
                classmethod(lambda cls, path: fake)):
            with mock.patch.object(sys, "stdout", out):
                rc = func(args)
        return rc, out.getvalue()

    def extract_args(self, entry=0, all_entries=False):
        return types.SimpleNamespace(
            file="ignored.forge", out=str(self.dir / "out"),
            entry=entry, all=all_entries)

    def test_extract_rejects_entry_past_the_end(self):
        fake = _FakeForge(self.entries)
        rc, text = self.run_cmd(probe_cli.cmd_extract,
                                self.extract_args(entry=5), fake)
        self.assertEqual(rc, 2)
        result = json.loads(text.strip().splitlines()[-1])
        self.assertFalse(result["ok"])
        self.assertIn("out of range", result["error"])

    def test_extract_rejects_a_negative_entry(self):
        fake = _FakeForge(self.entries)
        rc, text = self.run_cmd(probe_cli.cmd_extract,
                                self.extract_args(entry=-1), fake)
        self.assertEqual(rc, 2)
        result = json.loads(text.strip().splitlines()[-1])
        self.assertFalse(result["ok"])

    def test_extract_failure_is_reported_not_raised(self):
        fake = _FakeForge(self.entries,
                          extract_error=ForgeError("payload unreadable"))
        rc, text = self.run_cmd(probe_cli.cmd_extract,
                                self.extract_args(entry=0), fake)
        self.assertEqual(rc, 1)
        result = json.loads(text.strip().splitlines()[-1])
        self.assertFalse(result["ok"])
        self.assertIn("payload unreadable", result["error"])
        self.assertEqual(list((self.dir / "out").iterdir()), [])

    def test_extract_leaves_no_temp_file_behind(self):
        # Extract writes through a temp file in the output
        # folder and renames it into place; a finished run
        # leaves exactly the entry file, no temp alongside.
        fake = _FakeForge(self.entries)
        rc, _text = self.run_cmd(probe_cli.cmd_extract,
                                 self.extract_args(entry=0), fake)
        self.assertEqual(rc, 0)
        written = list((self.dir / "out").iterdir())
        self.assertEqual([p.name for p in written], ["0_-_One.data"])
        self.assertEqual(written[0].read_bytes(), b"payload")

    def test_verify_failure_is_reported_not_raised(self):
        fake = _FakeForge(self.entries,
                          verify_error=ForgeError("short read inside forge"))
        args = types.SimpleNamespace(file="ignored.forge")
        rc, text = self.run_cmd(probe_cli.cmd_verify, args, fake)
        self.assertEqual(rc, 1)
        result = json.loads(text.strip().splitlines()[-1])
        self.assertFalse(result["ok"])
        self.assertIn("short read inside forge", result["error"])


class TestCliMain(unittest.TestCase):
    """The list, rebuild, and inspect --json commands driven
    through main() itself, argument parsing included, against
    the synthetic forge from test_forge."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.forge_file = self.dir / "DataPC_synthetic.forge"
        build_forge(self.forge_file)
        self.forge_bytes = self.forge_file.read_bytes()

    def run_main(self, argv):
        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out):
            rc = cli_main(argv)
        return rc, out.getvalue()

    def test_list_through_main(self):
        rc, text = self.run_main(["list", str(self.forge_file)])
        self.assertEqual(rc, 0)
        self.assertIn("forge version: 27", text)
        self.assertIn("entries: 3", text)
        self.assertIn("GlobalMetaFile", text)
        self.assertIn("LIB_Test_DiffuseMap", text)
        self.assertIn("ACVI_Test", text)

    def test_rebuild_through_main_round_trips(self):
        out_file = self.dir / "rebuilt.forge"
        rc, text = self.run_main(
            ["rebuild", str(self.forge_file), str(out_file)])
        self.assertEqual(rc, 0)
        self.assertIn(f"rebuilt: {out_file}", text)
        # A rebuild with no replacements is byte for byte the
        # input, and the input itself is left alone.
        self.assertEqual(out_file.read_bytes(), self.forge_bytes)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.forge_bytes)

    def test_inspect_json_through_main(self):
        rc, text = self.run_main(
            ["inspect", str(self.forge_file), "--json"])
        self.assertEqual(rc, 0)
        result = json.loads(text)
        self.assertTrue(result["ok"])
        self.assertEqual(result["path"], str(self.forge_file))
        self.assertEqual(result["size"], len(self.forge_bytes))
        self.assertEqual(result["sha256"], hashlib.sha256(
            self.forge_bytes).hexdigest())
        self.assertTrue(
            result["format_claim"].startswith("NONE"))
        self.assertEqual(len(result["u32le_header_first16"]), 16)
        self.assertFalse(result["looks_empty"])

    def test_extract_through_main(self):
        out_dir = self.dir / "out"
        rc, text = self.run_main(
            ["extract", str(self.forge_file), str(out_dir),
             "--entry", "1"])
        self.assertEqual(rc, 0)
        written = list(out_dir.iterdir())
        self.assertEqual([p.name for p in written],
                         ["1_-_LIB_Test_DiffuseMap.data"])
        self.assertEqual(written[0].read_bytes(), b"A" * 40000)
        self.assertIn("1\t40000\t", text)


if __name__ == "__main__":
    unittest.main()
