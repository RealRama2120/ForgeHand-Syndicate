"""Tests for the Windows-side pieces of forgeprobe.

The lzo999 helper lookup takes its platform and folder locations
as arguments, so the Windows candidate order is pinned here on any
host. The non-Windows order is pinned too: it must stay the single
home default it has always been. A second test pins the frozen
program's application manifest, which is what makes the frozen
program long path aware on Windows.

Two more classes pin Windows behaviour the Linux filesystem
cannot show directly: the DLL directory registrations behind the
LZO library load (whose handles have to be kept, or Windows
forgets the registration), and the extract command's refusal of
entry names that are not safe file names on Windows.

The manifest test also reads the Windows build workflow and pins
that its freeze step passes the manifest. The manifest file on
its own does nothing: if the workflow ever drops the flag, the
frozen program silently loses long path awareness, so the two
halves are pinned together here.
"""
import ctypes
import gc
import os
import sys
import tempfile
import types
import unittest
import weakref
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from forgeprobe import cli as probe_cli
from forgeprobe import forge


class Lzo999CandidateTests(unittest.TestCase):
    def test_linux_candidates_are_the_home_default_only(self):
        home = Path("/home/someone")
        got = forge._lzo999_candidates(platform="linux", home=home)
        self.assertEqual(
            got, [home / "workspace" / "tools" / "lzo999" / "lzo999"])

    def test_darwin_candidates_are_the_home_default_only(self):
        home = Path("/Users/someone")
        got = forge._lzo999_candidates(platform="darwin", home=home)
        self.assertEqual(
            got, [home / "workspace" / "tools" / "lzo999" / "lzo999"])

    def test_windows_candidate_order(self):
        home = Path("C:/Users/someone")
        got = forge._lzo999_candidates(
            platform="win32",
            executable="C:/ForgeHand/forgehand.exe",
            meipass="C:/ForgeHand/_internal",
            home=home)
        self.assertEqual(got, [
            Path("C:/ForgeHand/lzo999.exe"),
            Path("C:/ForgeHand/_internal/lzo999.exe"),
            home / "workspace" / "tools" / "lzo999" / "lzo999.exe",
            home / "workspace" / "tools" / "lzo999" / "lzo999",
        ])

    def test_windows_without_a_bundle_folder_skips_it(self):
        home = Path("C:/Users/someone")
        got = forge._lzo999_candidates(
            platform="win32",
            executable="C:/ForgeHand/forgehand.exe",
            meipass=None,
            home=home)
        self.assertEqual(got, [
            Path("C:/ForgeHand/lzo999.exe"),
            home / "workspace" / "tools" / "lzo999" / "lzo999.exe",
            home / "workspace" / "tools" / "lzo999" / "lzo999",
        ])

    def test_env_var_wins_over_every_candidate(self):
        with mock.patch.dict(os.environ,
                             {"FORGE_LZO999": "X:/set/by/hand.exe"}):
            self.assertEqual(forge._lzo999_path(), "X:/set/by/hand.exe")

    def test_first_existing_candidate_wins(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            first = root / "a" / "lzo999.exe"
            second = root / "b" / "lzo999.exe"
            second.parent.mkdir(parents=True)
            second.write_bytes(b"x")
            with mock.patch.object(forge, "_lzo999_candidates",
                                   return_value=[first, second]):
                with mock.patch.dict(os.environ, {}, clear=True):
                    self.assertEqual(forge._lzo999_path(), str(second))
            first.parent.mkdir(parents=True)
            first.write_bytes(b"x")
            with mock.patch.object(forge, "_lzo999_candidates",
                                   return_value=[first, second]):
                with mock.patch.dict(os.environ, {}, clear=True):
                    self.assertEqual(forge._lzo999_path(), str(first))

    def test_no_existing_candidate_returns_none(self):
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "nope" / "lzo999"
            with mock.patch.object(forge, "_lzo999_candidates",
                                   return_value=[missing]):
                with mock.patch.dict(os.environ, {}, clear=True):
                    self.assertIsNone(forge._lzo999_path())


class ManifestTests(unittest.TestCase):
    def test_manifest_declares_long_path_awareness(self):
        manifest = (Path(__file__).resolve().parent.parent
                    / "tools" / "forgehand.manifest")
        self.assertTrue(manifest.exists(),
                        "tools/forgehand.manifest is missing")
        text = manifest.read_text(encoding="utf-8")
        self.assertIn("longPathAware", text)
        self.assertIn(">true</longPathAware>", text)

    def test_workflow_freeze_step_passes_the_manifest(self):
        workflow = (Path(__file__).resolve().parent.parent
                    / ".github" / "workflows" / "windows-build.yml")
        if not workflow.exists():
            self.skipTest("this tree carries no workflow file; "
                          "the staging tree pins the freeze step")
        text = workflow.read_text(encoding="utf-8")
        self.assertIn("--manifest tools/forgehand.manifest", text,
                      "the workflow freeze step no longer passes "
                      "tools/forgehand.manifest, so the frozen "
                      "program would lose long path awareness")


class _DllDirCookie:
    """Stand-in for the handle os.add_dll_directory returns."""


class DllDirectoryHandleTests(unittest.TestCase):
    """os.add_dll_directory registers a folder only for as long
    as the handle it returns is alive: when the handle is
    collected, Windows takes the folder back out of the DLL
    search path. The loader used to drop the handles at the end
    of the statement, so on a from-source Windows run the PATH
    folders (an MSYS2 bin folder, say) were unregistered again
    before the LZO library was ever loaded, and the load failed
    with "LZO library not found" even though the library was
    right there. The frozen program never showed it because its
    packager registers the bundle folder itself. This test
    plays the Windows loader with stand-ins and pins that the
    handles are still held after the load.
    """

    def test_registered_dll_directories_stay_registered(self):
        refs = []

        def fake_add_dll_directory(folder):
            cookie = _DllDirCookie()
            refs.append(weakref.ref(cookie))
            return cookie

        stub_lib = types.SimpleNamespace(
            lzo1x_decompress=types.SimpleNamespace(),
            lzo1x_decompress_safe=types.SimpleNamespace())
        old_lib = forge._lzo
        old_handles = forge._dll_dir_handles
        forge._lzo = None
        forge._dll_dir_handles = []
        try:
            with tempfile.TemporaryDirectory() as td:
                with mock.patch.object(sys, "platform", "win32"), \
                        mock.patch.object(
                            os, "add_dll_directory",
                            fake_add_dll_directory, create=True), \
                        mock.patch.dict(os.environ, {"PATH": td}), \
                        mock.patch.object(
                            ctypes, "CDLL",
                            lambda name: stub_lib):
                    lib = forge._lzo_lib()
            self.assertIs(lib, stub_lib)
            self.assertEqual(len(refs), 1)
            gc.collect()
            self.assertIsNotNone(
                refs[0](),
                "the DLL directory handle was dropped, so Windows "
                "would unregister the folder before the load")
            self.assertEqual(len(forge._dll_dir_handles), 1)
        finally:
            forge._lzo = old_lib
            forge._dll_dir_handles = old_handles


class _FakeForge:
    def __init__(self, entries):
        self.entries = entries

    def extract_entry(self, entry):
        return b"payload"


class ExtractNameSafetyTests(unittest.TestCase):
    """Extract writes one file per entry, named from the entry
    name inside the file it read. A name with a path separator
    writes outside the output folder on any system; a name with
    a colon silently becomes a Windows alternate data stream;
    the other Windows-forbidden characters fail outright there.
    All of those names write fine on Linux, so the refusal is
    pinned here directly.
    """

    def test_plain_names_are_safe(self):
        for name in ("2185_-_ACVI_CHR_P_JacobFrye.data",
                     "0_-_GlobalMetaFile.data", "12.data"):
            self.assertTrue(probe_cli._entry_name_is_safe(name),
                            name)

    def test_windows_unsafe_names_are_refused(self):
        for name in ("1_-_ACVI:CHR.data", "1_-_ACVI\\CHR.data",
                     "1_-_ACVI/CHR.data", "1_-_A?B.data",
                     "1_-_A*B.data", "1_-_A<B.data", "1_-_A|B.data",
                     '1_-_A"B.data', "1_-_A\x01B.data", ""):
            self.assertFalse(probe_cli._entry_name_is_safe(name),
                             name)

    def test_extract_refuses_an_unsafe_entry_name(self):
        entry = types.SimpleNamespace(number=7, name="Bad:Name")
        fake = _FakeForge([entry])
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            args = types.SimpleNamespace(
                file="ignored.forge", out=str(out_dir),
                all=True, entry=0)
            with mock.patch.object(
                    forge.Forge, "open",
                    classmethod(lambda cls, path: fake)):
                rc = probe_cli.cmd_extract(args)
            self.assertEqual(rc, 1)
            self.assertEqual(list(out_dir.iterdir()), [])

    def test_extract_writes_a_safe_entry_name(self):
        entry = types.SimpleNamespace(
            number=7, name="ACVI_CHR_P_JacobFrye")
        fake = _FakeForge([entry])
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            args = types.SimpleNamespace(
                file="ignored.forge", out=str(out_dir),
                all=True, entry=0)
            with mock.patch.object(
                    forge.Forge, "open",
                    classmethod(lambda cls, path: fake)):
                rc = probe_cli.cmd_extract(args)
            self.assertEqual(rc, 0)
            written = out_dir / "7_-_ACVI_CHR_P_JacobFrye.data"
            self.assertEqual(written.read_bytes(), b"payload")


if __name__ == "__main__":
    unittest.main()
