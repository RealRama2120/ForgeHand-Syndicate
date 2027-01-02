"""Tests for the first run setup (forgehand.firstrun) and for
the CLI filling in the game folder from the setup record.

Everything runs in temporary folders: a fake program folder
(with a stand-in dxgi.dll next to it, as in the release zip),
a fake desktop, and fake game folders. A 2.0 setup never
touches a shortcut; the shortcut stand-in (a dict of
properties plus a marker file, because the real functions
only work on Windows) exists for the 1.x migration tests,
which plant a wired shortcut and check that setup puts the
original back byte for byte. Everything else in setup runs
for real.
"""
import hashlib
import io
import json
import ntpath
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
# so the fixture builders in test_forgehand import the same way
# whether the suite runs by discovery or by module name
sys.path.insert(0, str(Path(__file__).resolve().parent))

from forgehand import firstrun
from forgehand import cli as fh_cli
from forgehand.cli import main as cli_main
from forgehand.handler import (LOCK_NAME, LOCK_STALE_SECONDS,
                               RunLock, SyncResult)

FORGE_REL = "dlc_14/DataPC_14_dlc.forge"
GAME_LINK_NAME = firstrun.GAME_SHORTCUT_STEM + ".lnk"
GAME_URL_NAME = firstrun.GAME_SHORTCUT_STEM + ".url"
ORIGINAL_PROPS = {
    "target": r"C:\Program Files (x86)\Ubisoft\Ubisoft Game "
              r"Launcher\UbisoftGameLauncher.exe",
    "arguments": "",
    "working_dir": r"C:\Program Files (x86)\Ubisoft",
    "icon_location": r"C:\Icons\acs.ico,0",
    "description": "Assassin's Creed Syndicate",
}


class FakeShortcuts:
    """Stand-in for the firstrun shortcut seams. Properties
    live in a dict; updating writes a marker file so existence
    checks behave like the real thing."""

    def __init__(self):
        self.props = {}
        self.reads = []
        self.updates = []

    def plant(self, link_path, **props):
        full = {"target": "", "arguments": "", "working_dir": "",
                "icon_location": "", "description": ""}
        full.update(props)
        self.props[str(link_path)] = full
        Path(link_path).write_bytes(b"stand-in shortcut")

    def read(self, link_path):
        self.reads.append(Path(link_path))
        if str(link_path) not in self.props:
            raise firstrun.SetupError("fake: unknown shortcut")
        return dict(self.props[str(link_path)])

    def update(self, link_path, target=None, arguments=None,
               working_dir=None, icon_location=None,
               description=None):
        self.updates.append(Path(link_path))
        current = self.props.setdefault(
            str(link_path),
            {"target": "", "arguments": "", "working_dir": "",
             "icon_location": "", "description": ""})
        for field, value in (("target", target),
                             ("arguments", arguments),
                             ("working_dir", working_dir),
                             ("icon_location", icon_location),
                             ("description", description)):
            if value is not None:
                current[field] = value
        Path(link_path).write_bytes(b"stand-in shortcut")


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-config-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.base = self.tmp / "program"

    def test_config_write_and_read_round_trip(self):
        config = {"version": 2, "game_dir": "C:/Games/Syndicate",
                  "forge": FORGE_REL, "data_dir": None,
                  "launcher": "C:/Games/Syndicate/"
                              "ForgeHandLaunch.vbs",
                  "shortcut": None}
        firstrun.write_config(self.base, config)
        self.assertEqual(
            firstrun.config_path(self.base).name, "forgehand.json")
        self.assertEqual(firstrun.read_config(self.base), config)

    def test_config_file_bytes_are_exact(self):
        # The config carries the internet shortcut's original
        # text, \r\n endings and all. The file on disk must
        # hold exactly the bytes json.dumps produced: a text
        # mode write on Windows would translate the structural
        # \n characters to \r\n and fail this comparison, and
        # the read back must return the stored text untouched.
        import json
        config = {"version": 2, "game_dir": "C:/Games/Syndicate",
                  "forge": FORGE_REL, "data_dir": None,
                  "launcher": "C:/Games/Syndicate/"
                              "ForgeHandLaunch.vbs",
                  "shortcut": {"kind": "url",
                               "original_text":
                                   "[InternetShortcut]\r\n"
                                   "URL=uplay://launch/1875/0\r\n"}}
        firstrun.write_config(self.base, config)
        raw = firstrun.config_path(self.base).read_bytes()
        self.assertEqual(
            raw, json.dumps(config, indent=2).encode("utf-8"))
        self.assertEqual(firstrun.read_config(self.base), config)

    def test_run_vbs_writes_the_temp_script_byte_exact(self):
        # The shortcut seam scripts carry \r\n endings, like
        # the launcher. Capture the temp file while the mocked
        # cscript call runs and compare its bytes exactly: a
        # text mode write without newline="" doubles every
        # carriage return on Windows and fails this. The
        # stand-in also returns the cscript output as bytes,
        # as the real subprocess call now does, and records
        # how it was called.
        import types
        lines = ["Dim shell", 'WScript.Echo "target=x"']
        captured = {}

        def fake_run(cmd, **kw):
            captured["raw"] = Path(cmd[2]).read_bytes()
            captured["kwargs"] = kw
            return types.SimpleNamespace(
                returncode=0, stdout=b"target=x\n", stderr=b"")

        with mock.patch.object(firstrun.subprocess, "run",
                               fake_run):
            out = firstrun._run_vbs(lines)
        self.assertEqual(out, "target=x\n")
        # the output is taken as bytes and decoded by the
        # seam itself, never through subprocess text mode
        self.assertFalse(captured["kwargs"].get("text"))
        expected = ("\r\n".join(lines) + "\r\n").encode("utf-16")
        self.assertEqual(captured["raw"], expected)
        self.assertNotIn("\r\r", captured["raw"].decode("utf-16"))

    def test_run_vbs_decodes_cscript_output_from_bytes(self):
        # cscript writes in the console code page, which is
        # not the encoding subprocess text mode would decode
        # with; a shortcut property holding a letter outside
        # the locale set would be recorded garbled. The seam
        # decodes the captured bytes itself, with the codec
        # that matches the console, so the stand-in encodes
        # its output with that codec and the value must come
        # back whole.
        import types
        codec = "mbcs" if sys.platform == "win32" else "utf-8"
        value = "C:\\Games\\café\\acs.exe"
        raw = f"target={value}\n".encode(codec)

        def fake_run(cmd, **kw):
            return types.SimpleNamespace(
                returncode=0, stdout=raw, stderr=b"")

        with mock.patch.object(firstrun.subprocess, "run",
                               fake_run):
            out = firstrun._run_vbs(["Dim shell"])
        self.assertEqual(out, f"target={value}\n")

    def test_read_config_when_there_is_none(self):
        self.assertIsNone(firstrun.read_config(self.base))

    def test_read_config_damaged(self):
        self.base.mkdir(parents=True)
        path = firstrun.config_path(self.base)
        path.write_bytes(b"this is not json")
        with self.assertRaises(firstrun.SetupError):
            firstrun.read_config(self.base)
        path.write_bytes(b'{"version": 2}')
        with self.assertRaises(firstrun.SetupError):
            firstrun.read_config(self.base)

    def test_vbs_string_quoting(self):
        self.assertEqual(firstrun._vbs_string("plain"), '"plain"')
        self.assertEqual(firstrun._vbs_string('a"b'), '"a""b"')

    def test_shortcut_seams_refuse_off_windows(self):
        # The platform guard is the behavior off Windows, and
        # it can be pinned on any host by setting the
        # platform: the real seams refuse before they touch
        # anything. (The earlier form of this test skipped
        # itself on Windows, so it only ever ran where the
        # answer was already certain.)
        with mock.patch.object(sys, "platform", "linux"):
            with self.assertRaises(firstrun.SetupError):
                firstrun.read_shortcut(self.tmp / "x.lnk")
            with self.assertRaises(firstrun.SetupError):
                firstrun.update_shortcut(self.tmp / "x.lnk",
                                         target="t")

    def test_shortcut_seams_run_on_windows(self):
        # The real read and update bodies, driven with the
        # platform set to Windows and the script host
        # replaced: read builds its script and parses what
        # the host printed; update writes only the fields it
        # was given, then saves, and the file must be there
        # afterwards. This runs on any host, so the seam
        # internals are exercised everywhere, not just on a
        # Windows machine nobody tests on.
        link = self.tmp / "game.lnk"
        scripts = []

        def fake_read(lines):
            scripts.append(lines)
            return ("target=C:\\Games\\acs.exe\n"
                    "arguments=-x\n"
                    "working_dir=C:\\Games\n"
                    "icon_location=C:\\Icons\\acs.ico,0\n"
                    "description=Syndicate\n")

        with mock.patch.object(sys, "platform", "win32"), \
                mock.patch.object(firstrun, "_run_vbs",
                                  fake_read):
            props = firstrun.read_shortcut(link)
        self.assertEqual(props["target"], r"C:\Games\acs.exe")
        self.assertEqual(props["arguments"], "-x")
        self.assertEqual(props["working_dir"], r"C:\Games")
        self.assertEqual(props["icon_location"],
                         r"C:\Icons\acs.ico,0")
        self.assertEqual(props["description"], "Syndicate")
        read_script = "\n".join(scripts[0])
        self.assertIn("CreateShortcut", read_script)
        self.assertIn("link.TargetPath", read_script)

        def fake_update(lines):
            scripts.append(lines)
            link.write_bytes(b"stand-in shortcut")
            return ""

        with mock.patch.object(sys, "platform", "win32"), \
                mock.patch.object(firstrun, "_run_vbs",
                                  fake_update):
            firstrun.update_shortcut(
                link,
                target=r"C:\Windows\System32\wscript.exe",
                arguments='"ForgeHandLaunch.vbs"')
        update_script = "\n".join(scripts[1])
        self.assertIn(
            'link.TargetPath = '
            '"C:\\Windows\\System32\\wscript.exe"',
            update_script)
        self.assertIn("link.Save", update_script)
        self.assertNotIn("link.WorkingDirectory", update_script)
        self.assertNotIn("link.IconLocation", update_script)


class VersionAgreementTests(unittest.TestCase):
    """The VERSION file at the repo root and the package's
    __version__ are two spellings of the same release number
    (the workflow checks the tag against the file; the program
    reports the package value). They must never drift apart."""

    def test_version_file_matches_package_version(self):
        import forgehand
        version_file = Path(__file__).resolve().parent.parent \
            / "VERSION"
        if not version_file.exists():
            self.skipTest(
                "this tree has no VERSION file; the agreement "
                "is pinned in the public repo tree, which has "
                "one")
        self.assertEqual(
            version_file.read_text(encoding="utf-8").strip(),
            forgehand.__version__)


class DesktopDirTests(unittest.TestCase):
    """Where setup looks for the game's shortcut. The desktop
    folder is not always the one under the home folder: on
    Windows the resolver asks Windows first (the shell's
    Known Folder location, then the registry value behind
    it). Both lookups are seams and are replaced with
    stand-ins here, so no real shell or registry call runs.
    """

    def test_known_folder_location_wins_on_windows(self):
        known = r"C:\Users\someone\OneDrive\Desktop"
        with mock.patch.object(sys, "platform", "win32"), \
                mock.patch.object(
                    firstrun, "_desktop_from_known_folder",
                    return_value=known) as known_lookup, \
                mock.patch.object(
                    firstrun, "_desktop_from_registry",
                    return_value=r"C:\Users\someone\Desktop") \
                as registry_lookup:
            self.assertEqual(firstrun.desktop_dir(), Path(known))
        known_lookup.assert_called_once_with()
        registry_lookup.assert_not_called()

    def test_registry_value_is_the_fallback_on_windows(self):
        recorded = r"C:\Users\someone\OneDrive\Desktop"
        with mock.patch.object(sys, "platform", "win32"), \
                mock.patch.object(
                    firstrun, "_desktop_from_known_folder",
                    return_value=None), \
                mock.patch.object(
                    firstrun, "_desktop_from_registry",
                    return_value=recorded):
            self.assertEqual(firstrun.desktop_dir(),
                             Path(recorded))

    def test_home_desktop_when_no_windows_lookup_answers(self):
        with mock.patch.object(sys, "platform", "win32"), \
                mock.patch.object(
                    firstrun, "_desktop_from_known_folder",
                    return_value=None), \
                mock.patch.object(
                    firstrun, "_desktop_from_registry",
                    return_value=None):
            self.assertEqual(firstrun.desktop_dir(),
                             Path.home() / "Desktop")

    def test_no_windows_lookup_runs_off_windows(self):
        with mock.patch.object(sys, "platform", "linux"), \
                mock.patch.object(
                    firstrun, "_desktop_from_known_folder") \
                as known_lookup, \
                mock.patch.object(
                    firstrun, "_desktop_from_registry") \
                as registry_lookup:
            self.assertEqual(firstrun.desktop_dir(),
                             Path.home() / "Desktop")
        known_lookup.assert_not_called()
        registry_lookup.assert_not_called()

    def test_desktop_lookups_refuse_off_windows(self):
        # The guards are the behavior off Windows, pinned on
        # any host by setting the platform (the earlier form
        # of this test skipped itself on Windows).
        with mock.patch.object(sys, "platform", "linux"):
            self.assertIsNone(
                firstrun._desktop_from_known_folder())
            self.assertIsNone(firstrun._desktop_from_registry())
            self.assertIsNone(
                firstrun._public_desktop_from_known_folder())
            self.assertIsNone(firstrun.public_desktop_dir())

    def test_known_folder_lookup_asks_the_shell(self):
        # The real body of the Known Folder lookup, with the
        # platform set to Windows and a stand-in ctypes whose
        # shell call fills in the path: the seam returns what
        # the shell answered, and a failed shell call answers
        # None. Runs on any host, so the body is exercised
        # everywhere.
        holder = types.SimpleNamespace(value=None)

        def get_path(ref, flags, token, out):
            holder.value = r"C:\Users\someone\OneDrive\Desktop"
            return 0

        shell32 = types.SimpleNamespace(
            SHGetKnownFolderPath=get_path)
        ole32 = types.SimpleNamespace(
            CoTaskMemFree=lambda ptr: None)
        fake_ctypes = types.ModuleType("ctypes")
        fake_ctypes.create_string_buffer = \
            lambda data, size: b""
        fake_ctypes.c_wchar_p = lambda: holder
        fake_ctypes.c_long = int
        fake_ctypes.c_void_p = type("VoidP", (), {})
        fake_ctypes.byref = lambda obj: obj
        fake_ctypes.cast = lambda obj, kind: obj
        fake_ctypes.windll = types.SimpleNamespace(
            shell32=shell32, ole32=ole32)
        with mock.patch.object(sys, "platform", "win32"), \
                mock.patch.dict(sys.modules,
                                {"ctypes": fake_ctypes}):
            self.assertEqual(
                firstrun._desktop_from_known_folder(),
                r"C:\Users\someone\OneDrive\Desktop")
            shell32.SHGetKnownFolderPath = lambda *args: 1
            self.assertIsNone(
                firstrun._desktop_from_known_folder())

    def test_registry_lookup_expands_the_recorded_value(self):
        # The recorded value is a template; the seam expands
        # the environment entries in it before returning it.
        # A stand-in winreg module stands in for the real one,
        # which only exists on Windows, and the expansion
        # stands in with the Windows path rules, which are
        # the ones that expand the %NAME% form.
        fake = mock.MagicMock()
        fake.HKEY_CURRENT_USER = object()
        fake.QueryValueEx.return_value = (
            r"%FORGEHAND_TEST_DESKTOP%\Desktop", 2)
        with mock.patch.object(sys, "platform", "win32"), \
                mock.patch.dict(sys.modules, {"winreg": fake}), \
                mock.patch.object(os.path, "expandvars",
                                  ntpath.expandvars), \
                mock.patch.dict(
                    os.environ,
                    {"FORGEHAND_TEST_DESKTOP": r"D:\Moved"}):
            self.assertEqual(firstrun._desktop_from_registry(),
                             r"D:\Moved\Desktop")
        fake.CloseKey.assert_called_once()


class SetupCase(unittest.TestCase):
    # The bytes of the byte for byte copy of an internet
    # shortcut a 1.x setup kept, in the system ANSI code page:
    # the accented letter in the icon path is the single byte
    # 0xE9, which is not valid UTF-8, so a restore rebuilt
    # from decoded text would put back a damaged file and
    # only the kept copy can prove the restore byte exact.
    LEGACY_URL_BYTES = (
        b"[InternetShortcut]\r\n"
        b"URL=uplay://launch/1875/0\r\n"
        b"IconFile=C:\\Icons\\caf\xe9.ico\r\n"
        b"IconIndex=0\r\n")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-setup-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.base = self.tmp / "program"
        self.base.mkdir()
        self.desktop = self.tmp / "desktop"
        self.desktop.mkdir()
        self.fake = FakeShortcuts()
        for name, fn in (("read_shortcut", self.fake.read),
                         ("update_shortcut", self.fake.update)):
            patcher = mock.patch.object(firstrun, name, fn)
            patcher.start()
            self.addCleanup(patcher.stop)
        # The fixture program folder sits inside a temp folder
        # (that is where mkdtemp puts it), and on Windows the
        # run-from-temp guard would refuse every setup these
        # tests make. The guard has its own tests
        # (TempFolderGuardTests), which stop this patch and
        # exercise the real check; every other setup test is
        # about setup itself, so the guard is patched off here.
        self._temp_guard = mock.patch.object(
            firstrun, "_program_in_temp_folder", return_value=False)
        self._temp_guard.start()
        self.addCleanup(self._stop_temp_guard)
        # The package setup installs: a stand-in dxgi.dll
        # sitting next to the program folder, as it sits in
        # the release zip. SetupCase bases live in
        # <tmp>/program, so the package DLL is <tmp>/dxgi.dll.
        self.dll_bytes = (b"stand-in dxgi dll bytes "
                          b"ForgeHand/dxgi-proxy")
        (self.tmp / "dxgi.dll").write_bytes(self.dll_bytes)
        # The fixture program folder holds a stand-in
        # forgehand.exe, as the real frozen program folder
        # does. It matters on Windows: the program folder
        # is named "forgehand" and the 1.0 data folder was
        # named "ForgeHand", the same folder on a case
        # insensitive filesystem, and the exe is one of the
        # markers that tells the two apart.
        (self.base / "forgehand.exe").write_bytes(
            b"stand-in program")

    def _stop_temp_guard(self):
        if self._temp_guard is not None:
            self._temp_guard.stop()
            self._temp_guard = None

    def make_game(self, name="game"):
        game = self.tmp / name
        forge = game / FORGE_REL
        forge.parent.mkdir(parents=True)
        forge.write_bytes(b"stand-in forge bytes")
        return game

    def plant_game_link(self, **props):
        merged = dict(ORIGINAL_PROPS)
        merged.update(props)
        link = self.desktop / GAME_LINK_NAME
        self.fake.plant(link, **merged)
        return link

    def setup(self, game, **kw):
        return firstrun.setup_first_run(
            game, FORGE_REL, base_dir=self.base,
            desktop=self.desktop, **kw)

    def plant_legacy_install(self, game, kind="lnk"):
        """Plant the state a 1.x install leaves behind: a
        version 2 config next to the program, the launcher
        file in the game folder, the game's shortcut on the
        desktop wired at the launcher, and the byte for byte
        copy of the original shortcut plus a cleanup record
        carrying the shortcut fields in the data folder.
        Returns (link, copy_path, data)."""
        from forgehand.handler import write_cleanup_record
        data = Path(game) / "ForgeHandData"
        data.mkdir(parents=True, exist_ok=True)
        launcher = Path(game) / firstrun.LAUNCHER_NAME
        launcher.write_bytes(
            ("' " + firstrun.LAUNCHER_MARKER + "\r\n")
            .encode("utf-16"))
        link = self.desktop / GAME_LINK_NAME
        self.fake.plant(
            link,
            target=r"C:\Windows\System32\wscript.exe",
            arguments=f'"{launcher}"',
            working_dir=str(game),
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
                "version": 1, "game_dir": str(game),
                "data_dir": str(data),
                "launcher": str(launcher),
                "desktop": str(self.desktop),
                "shortcut_kind": "url",
                "shortcut_file": GAME_LINK_NAME,
                "shortcut_original_file": GAME_URL_NAME,
                "shortcut_copy": str(copy_path),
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
                "version": 1, "game_dir": str(game),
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
        firstrun.write_config(self.base, {
            "version": 2, "game_dir": str(game),
            "forge": FORGE_REL, "data_dir": None,
            "launcher": str(launcher), "shortcut": record,
            "shortcut_copy": str(copy_path)})
        write_cleanup_record(data, cleanup)
        return link, copy_path, data

    @property
    def game_link(self):
        return self.desktop / GAME_LINK_NAME

    def launcher_for(self, game):
        return Path(game) / firstrun.LAUNCHER_NAME


class PublicDesktopTests(SetupCase):
    """The game's shortcut can sit on the Public desktop: an
    installer that ran for every user puts it there, and
    Windows shows the two desktops merged, so the user sees
    a shortcut setup would never find if it only looked in
    their own desktop folder. Setup searches the Public
    desktop after the user's own, wires the shortcut where
    it sits, records that folder for the removal, and
    unsetup puts the shortcut back there."""

    def setUp(self):
        super().setUp()
        self.public = self.tmp / "public-desktop"
        self.public.mkdir()
        patcher = mock.patch.object(
            firstrun, "public_desktop_dir",
            return_value=self.public)
        patcher.start()
        self.addCleanup(patcher.stop)

    def plant_public_link(self, **props):
        merged = dict(ORIGINAL_PROPS)
        merged.update(props)
        link = self.public / GAME_LINK_NAME
        self.fake.plant(link, **merged)
        return link

    def test_find_checks_the_public_desktop(self):
        link = self.plant_public_link()
        self.assertEqual(
            firstrun._find_game_shortcut(self.desktop), link)

    def test_find_prefers_the_users_own_desktop(self):
        own = self.plant_game_link()
        self.plant_public_link()
        self.assertEqual(
            firstrun._find_game_shortcut(self.desktop), own)

    def test_migration_restores_a_public_shortcut(self):
        # The wired shortcut sits on the Public desktop: the
        # migration restore has to find it there and put the
        # original back there, not on the user's own desktop.
        game = self.make_game()
        _link, copy_path, _data = self.plant_legacy_install(game)
        public_link = self.public / GAME_LINK_NAME
        # move the planted wired shortcut to the Public
        # desktop, as an all-users installer would have left it
        self.game_link.unlink()
        self.fake.plant(
            public_link,
            target=r"C:\Windows\System32\wscript.exe",
            arguments=f'"{self.launcher_for(game)}"',
            working_dir=str(game),
            icon_location=ORIGINAL_PROPS["icon_location"],
            description=ORIGINAL_PROPS["description"])
        result = self.setup(game)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(public_link.read_bytes(),
                         copy_path.read_bytes())
        self.assertFalse(self.launcher_for(game).exists())
        self.assertEqual((game / "dxgi.dll").read_bytes(),
                         self.dll_bytes)

class DataDirCollisionTests(unittest.TestCase):
    """The 1.0 data folder was named "ForgeHand" and the
    program folder is named "forgehand": on a case
    insensitive filesystem those are the same folder, so
    the legacy data folder adoption in default_data_dir
    must never rename the installed program folder. A
    folder holding the program (forgehand.exe) or a setup
    record (forgehand.json) is the program folder, not a
    1.0 data folder."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(
            prefix="forgehand-datadir-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        self.game.mkdir()

    def test_the_config_name_matches_firstrun(self):
        from forgehand import handler
        self.assertEqual(handler.PROGRAM_CONFIG_NAME,
                         firstrun.CONFIG_NAME)

    def test_a_folder_holding_a_setup_record_is_not_adopted(self):
        from forgehand.handler import default_data_dir
        legacy = self.game / "ForgeHand"
        legacy.mkdir()
        (legacy / "forgehand.json").write_text("{}")
        self.assertEqual(default_data_dir(self.game),
                         self.game / "ForgeHandData")
        self.assertTrue(legacy.is_dir())
        self.assertFalse((self.game / "ForgeHandData").exists())

    def test_a_folder_holding_the_program_is_not_adopted(self):
        from forgehand.handler import default_data_dir
        legacy = self.game / "ForgeHand"
        legacy.mkdir()
        (legacy / "forgehand.exe").write_bytes(b"program")
        self.assertEqual(default_data_dir(self.game),
                         self.game / "ForgeHandData")
        self.assertTrue(legacy.is_dir())
        self.assertFalse((self.game / "ForgeHandData").exists())

    def test_a_plain_legacy_folder_is_still_adopted(self):
        from forgehand.handler import default_data_dir
        legacy = self.game / "ForgeHand"
        legacy.mkdir()
        (legacy / "state.bin").write_bytes(b"old state")
        self.assertEqual(default_data_dir(self.game),
                         self.game / "ForgeHandData")
        self.assertEqual(
            (self.game / "ForgeHandData" / "state.bin")
            .read_bytes(), b"old state")


class SetupTests(SetupCase):
    def test_setup_installs_the_program_and_the_dll(self):
        game = self.make_game()
        link = self.plant_game_link()
        before = sorted(p.name for p in self.desktop.iterdir())
        result = self.setup(game)
        self.assertTrue(result.ok, result.message)
        self.assertIsNone(result.shortcut_path)
        self.assertIn("dxgi.dll", result.message)
        config = firstrun.read_config(self.base)
        self.assertEqual(config["version"], 3)
        self.assertEqual(config["game_dir"], str(game))
        self.assertEqual(config["forge"], FORGE_REL)
        self.assertIsNone(config["data_dir"])
        self.assertEqual(config["program_dir"],
                         str(game / "forgehand"))
        self.assertEqual(config["dll"], str(game / "dxgi.dll"))
        self.assertEqual(
            config["dll_sha256"],
            hashlib.sha256(self.dll_bytes).hexdigest())
        self.assertEqual(config["sync_contract"], 2)
        self.assertNotIn("shortcut", config)
        self.assertNotIn("launcher", config)
        # the program folder was copied into the game folder,
        # with its own copy of the setup record next to the
        # program there
        self.assertTrue((game / "forgehand").is_dir())
        installed = firstrun.read_config(game / "forgehand")
        self.assertEqual(installed["game_dir"], str(game))
        # the DLL landed in the game folder, byte for byte
        self.assertEqual((game / "dxgi.dll").read_bytes(),
                         self.dll_bytes)
        # no launcher file, and the desktop is untouched: the
        # game's shortcut keeps its original properties and
        # nothing was added or changed
        self.assertFalse(self.launcher_for(game).exists())
        self.assertEqual(self.fake.updates, [])
        self.assertEqual(self.fake.props[str(link)],
                         ORIGINAL_PROPS)
        after = sorted(p.name for p in self.desktop.iterdir())
        self.assertEqual(before, after)
        # the cleanup record names the install for the DLL's
        # absence path, and carries no shortcut fields
        from forgehand.handler import read_cleanup_record
        data = game / "ForgeHandData"
        cleanup = read_cleanup_record(data)
        self.assertIsNotNone(cleanup)
        self.assertEqual(cleanup["game_dir"], str(game))
        self.assertEqual(cleanup["data_dir"], str(data))
        self.assertEqual(cleanup["dll"], str(game / "dxgi.dll"))
        self.assertEqual(cleanup["dll_sha256"],
                         config["dll_sha256"])
        self.assertEqual(cleanup["forges"], [])
        self.assertNotIn("shortcut_file", cleanup)
        self.assertNotIn("launcher", cleanup)

    def test_shell_notify_never_raises(self):
        # The notice is best effort: off Windows it reports
        # that it did nothing, and on a host where the shell
        # call cannot be made at all (this test host has no
        # Windows shell library behind the seam) the failure
        # is reported as a status instead of reaching setup.
        status = firstrun._notify_shell_of_change(
            removed=Path("gone.url"), added=Path("new.lnk"))
        self.assertIsInstance(status, str)
        self.assertTrue(status)
        with mock.patch.object(sys, "platform", "win32"):
            status = firstrun._notify_shell_of_change(
                removed=Path("gone.url"), added=Path("new.lnk"))
            self.assertIsInstance(status, str)
            self.assertTrue(status)

    def test_url_shortcut_read_and_restore_are_byte_exact(self):
        # The .url round trip on its own: a file whose bytes
        # use \r\n endings is read with those endings intact,
        # and the restore path writes back exactly the bytes
        # it was given. Neither direction may pass through
        # text mode, where Windows translates line endings.
        url_bytes = ("[InternetShortcut]\r\n"
                     "URL=uplay://launch/1875/0\r\n"
                     "IconFile=C:\\Icons\\acs.ico\r\n"
                     "IconIndex=0\r\n").encode("utf-8")
        url_path = self.desktop / GAME_URL_NAME
        url_path.write_bytes(url_bytes)
        info = firstrun.read_url_shortcut(url_path)
        self.assertEqual(info["text"],
                         url_bytes.decode("utf-8"))
        self.assertNotIn("\r\r", info["text"])
        self.assertEqual(info["url"], "uplay://launch/1875/0")
        # restore: the .lnk setup made is removed and the
        # .url file comes back with the same bytes
        link = self.desktop / GAME_LINK_NAME
        link.write_bytes(b"stand-in shortcut")
        record = {"file": GAME_LINK_NAME, "kind": "url",
                  "original_file": GAME_URL_NAME,
                  "original_text": info["text"]}
        url_path.unlink()
        firstrun._restore_shortcut(record, self.desktop, [])
        self.assertFalse(link.exists())
        self.assertEqual(url_path.read_bytes(), url_bytes)

    def test_setup_without_a_game_shortcut(self):
        # No desktop shortcut for the game anywhere: a 2.0
        # setup does not need one. The DLL in the game folder
        # is the trigger, so setup simply installs.
        game = self.make_game()
        result = self.setup(game)
        self.assertTrue(result.ok, result.message)
        self.assertIsNone(result.shortcut_path)
        self.assertEqual((game / "dxgi.dll").read_bytes(),
                         self.dll_bytes)
        self.assertEqual(self.fake.updates, [])
        self.assertEqual(self.fake.reads, [])

    def test_setup_twice_with_same_settings_is_fine(self):
        game = self.make_game()
        self.plant_game_link()
        self.assertTrue(self.setup(game).ok)
        again = self.setup(game)
        self.assertTrue(again.ok, again.message)
        self.assertIn("already set up", again.message)
        # if the DLL goes missing, setup puts it back
        (game / "dxgi.dll").unlink()
        third = self.setup(game)
        self.assertTrue(third.ok, third.message)
        self.assertIn("already set up", third.message)
        self.assertEqual((game / "dxgi.dll").read_bytes(),
                         self.dll_bytes)
        # a refreshed package DLL replaces ForgeHand's own
        # installed one (the recorded hash is what proves the
        # file in the game folder is ForgeHand's to replace)
        (self.tmp / "dxgi.dll").write_bytes(
            b"newer dll bytes ForgeHand/dxgi-proxy")
        fourth = self.setup(game)
        self.assertTrue(fourth.ok, fourth.message)
        self.assertEqual((game / "dxgi.dll").read_bytes(),
                         b"newer dll bytes ForgeHand/dxgi-proxy")

    def test_setup_explains_a_permission_failure(self):
        # A write Windows refuses (the program put in a
        # protected folder, or a protected game folder)
        # reaches the user as plain words naming the likely
        # cause, not as the raw system error.
        game = self.make_game()
        self.plant_game_link()
        with mock.patch.object(
                firstrun, "_install_dll",
                side_effect=PermissionError(
                    13, "Permission denied")):
            result = self.setup(game)
        self.assertFalse(result.ok)
        self.assertIn("not allowed to write", result.message)
        self.assertIn("protected", result.message)
        self.assertNotIn("Errno", result.message)

    def test_setup_for_a_different_game_is_refused(self):
        game_a = self.make_game("game-a")
        game_b = self.make_game("game-b")
        self.plant_game_link()
        self.assertTrue(self.setup(game_a).ok)
        result = self.setup(game_b)
        self.assertFalse(result.ok)
        self.assertIn("already set up for a different game folder",
                      result.message)
        self.assertIn("uninstall", result.message)
        config = firstrun.read_config(self.base)
        self.assertEqual(config["game_dir"], str(game_a))
        self.assertFalse((game_b / "dxgi.dll").exists())
        self.assertFalse((game_b / "forgehand").exists())

    def test_setup_refuses_a_foreign_dll(self):
        # A dxgi.dll already in the game folder that is not
        # ForgeHand's (another mod's or tool's file) stops
        # setup cold: it is never overwritten, and nothing
        # else is installed either.
        game = self.make_game()
        foreign = game / "dxgi.dll"
        foreign.write_bytes(b"someone else's dxgi dll")
        self.plant_game_link()
        result = self.setup(game)
        self.assertFalse(result.ok)
        self.assertIn("another dxgi.dll", result.message)
        self.assertIn("will not replace it", result.message)
        self.assertEqual(foreign.read_bytes(),
                         b"someone else's dxgi dll")
        self.assertIsNone(firstrun.read_config(self.base))
        self.assertFalse((game / "forgehand").exists())
        self.assertEqual(self.fake.updates, [])

    def test_setup_in_place_verifies_instead_of_copying(self):
        # The Vortex deploy case: the program folder already
        # sits inside the game folder and the package DLL is
        # the game folder's dxgi.dll itself. Setup verifies
        # in place, copies nothing, and records the DLL that
        # is there.
        game = self.make_game()
        base = game / "forgehand"
        base.mkdir()
        (base / "forgehand.exe").write_bytes(b"stand-in exe")
        deployed = b"deployed dll bytes ForgeHand/dxgi-proxy"
        (game / "dxgi.dll").write_bytes(deployed)
        result = firstrun.setup_first_run(
            game, FORGE_REL, base_dir=base, desktop=self.desktop)
        self.assertTrue(result.ok, result.message)
        self.assertEqual((game / "dxgi.dll").read_bytes(),
                         deployed)
        config = firstrun.read_config(base)
        self.assertEqual(config["program_dir"], str(base))
        self.assertEqual(
            config["dll_sha256"],
            hashlib.sha256(deployed).hexdigest())

    def test_setup_in_place_refuses_a_foreign_dll(self):
        # The in-place route does not run on presence: a
        # game folder dxgi.dll without ForgeHand's marker
        # (ReShade's, say) is foreign there too, and setup
        # refuses it instead of recording it as ForgeHand's
        # and deleting it at a later unsetup.
        game = self.make_game()
        base = game / "forgehand"
        base.mkdir()
        (base / "forgehand.exe").write_bytes(b"stand-in exe")
        (game / "dxgi.dll").write_bytes(b"someone else's dll")
        result = firstrun.setup_first_run(
            game, FORGE_REL, base_dir=base, desktop=self.desktop)
        self.assertFalse(result.ok)
        self.assertIn("another dxgi.dll", result.message)
        self.assertEqual((game / "dxgi.dll").read_bytes(),
                         b"someone else's dll")
        self.assertIsNone(firstrun.read_config(base))

    def test_setup_refuses_a_package_dll_without_the_marker(self):
        # The DLL beside the program folder in the package
        # is identified by its marker too: a package whose
        # dxgi.dll is not ForgeHand's DLL is not installed
        # from.
        game = self.make_game()
        (self.tmp / "dxgi.dll").write_bytes(b"not the dll")
        result = self.setup(game)
        self.assertFalse(result.ok)
        self.assertIn("does not carry ForgeHand's marker",
                      result.message)
        self.assertFalse((game / "dxgi.dll").exists())
        self.assertIsNone(firstrun.read_config(self.base))

    def test_setup_upgrades_a_version_1_record(self):
        game = self.make_game()
        link = self.plant_game_link()
        old_link = self.desktop / firstrun.OLD_SHORTCUT_FILE
        old_link.write_bytes(b"the version 1.0 shortcut")
        firstrun.write_config(self.base, {
            "version": 1, "game_dir": str(game),
            "forge": FORGE_REL, "data_dir": None,
            "shortcut": str(old_link)})
        result = self.setup(game)
        self.assertTrue(result.ok, result.message)
        self.assertFalse(old_link.exists())
        config = firstrun.read_config(self.base)
        self.assertEqual(config["version"], 3)
        self.assertEqual((game / "dxgi.dll").read_bytes(),
                         self.dll_bytes)
        # the game's own shortcut was never ForgeHand's to
        # wire in 1.0, and 2.0 leaves it exactly as it was
        self.assertEqual(self.fake.props[str(link)],
                         ORIGINAL_PROPS)

    def test_setup_needs_the_forge_in_the_game_folder(self):
        bare = self.tmp / "not-a-game"
        bare.mkdir()
        result = self.setup(bare)
        self.assertFalse(result.ok)
        self.assertIsNone(firstrun.read_config(self.base))
        self.assertEqual(self.fake.updates, [])
        missing = self.setup(self.tmp / "no-such-folder")
        self.assertFalse(missing.ok)

    def test_unrelated_shortcuts_are_never_touched(self):
        other = self.desktop / "Some Other Game.lnk"
        self.fake.plant(other, target=r"C:\Games\other.exe",
                        arguments="-x",
                        icon_location=r"C:\Icons\other.ico,0")
        game = self.make_game()
        self.plant_game_link()
        self.assertTrue(self.setup(game).ok)
        self.assertTrue(firstrun.remove_setup(
            base_dir=self.base, desktop=self.desktop).ok)
        self.assertEqual(self.fake.props[str(other)]["target"],
                         r"C:\Games\other.exe")
        self.assertEqual(self.fake.props[str(other)]["arguments"],
                         "-x")


class MigrationTests(SetupCase):
    """Setup against a planted 1.x install: the shortcut
    wiring comes undone completely (the original shortcut
    back byte for byte from the kept copy, hash checked, and
    the launcher file deleted) before the DLL install
    proceeds, and a shortcut that cannot be put back stops
    the migration with nothing half done."""

    def test_migration_restores_a_lnk_shortcut_byte_for_byte(self):
        game = self.make_game()
        link, copy_path, _data = self.plant_legacy_install(game)
        result = self.setup(game)
        self.assertTrue(result.ok, result.message)
        self.assertIn("old shortcut wiring was removed",
                      result.message)
        self.assertEqual(link.read_bytes(),
                         copy_path.read_bytes())
        self.assertFalse(self.launcher_for(game).exists())
        self.assertEqual((game / "dxgi.dll").read_bytes(),
                         self.dll_bytes)
        config = firstrun.read_config(self.base)
        self.assertEqual(config["version"], 3)
        self.assertNotIn("shortcut", config)
        from forgehand.handler import read_cleanup_record
        cleanup = read_cleanup_record(game / "ForgeHandData")
        self.assertNotIn("shortcut_file", cleanup)
        self.assertNotIn("launcher", cleanup)

    def test_migration_restores_an_ansi_url_shortcut(self):
        # The kept copy holds an internet shortcut stored in
        # the system ANSI code page (see LEGACY_URL_BYTES):
        # only a byte for byte restore from the copy puts it
        # back undamaged.
        game = self.make_game()
        _link, _copy, _data = self.plant_legacy_install(
            game, kind="url")
        result = self.setup(game)
        self.assertTrue(result.ok, result.message)
        url_path = self.desktop / GAME_URL_NAME
        self.assertFalse(self.game_link.exists())
        self.assertTrue(url_path.exists())
        self.assertEqual(url_path.read_bytes(),
                         self.LEGACY_URL_BYTES)
        self.assertFalse(self.launcher_for(game).exists())
        self.assertEqual((game / "dxgi.dll").read_bytes(),
                         self.dll_bytes)

    def test_migration_from_the_cleanup_record_alone(self):
        # The old program folder (and its config) is gone;
        # the cleanup record and the kept copy in the data
        # folder still name the true original, and the
        # migration works from them.
        game = self.make_game()
        link, copy_path, _data = self.plant_legacy_install(game)
        firstrun.config_path(self.base).unlink()
        result = self.setup(game)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(link.read_bytes(),
                         copy_path.read_bytes())
        self.assertFalse(self.launcher_for(game).exists())
        config = firstrun.read_config(self.base)
        self.assertEqual(config["version"], 3)

    def test_migration_stops_when_the_shortcut_cannot_be_put_back(self):
        # The shortcut is still wired but the kept copy of
        # the original is gone: setup stops, says why, and
        # nothing is half migrated (the launcher stays, no
        # DLL is installed, the old record stays).
        game = self.make_game()
        _link, copy_path, _data = self.plant_legacy_install(game)
        copy_path.unlink()
        result = self.setup(game)
        self.assertFalse(result.ok)
        self.assertIn("cannot be put back", result.message)
        self.assertTrue(self.launcher_for(game).exists())
        self.assertFalse((game / "dxgi.dll").exists())
        self.assertFalse((game / "forgehand").exists())
        config = firstrun.read_config(self.base)
        self.assertEqual(config["version"], 2)


class TempFolderGuardTests(SetupCase):
    """Setup refuses to run from a Windows temp folder. That
    is where the program lands when it is run from inside
    the downloaded zip without being extracted first, and
    Windows cleaning the folder out later would look exactly
    like a removal to the launcher, which would then remove
    an install that never really existed anywhere else."""

    def setUp(self):
        super().setUp()
        # These tests exercise the real guard; SetupCase
        # patches it off for the other setup tests.
        self._stop_temp_guard()
        # A controlled home, so the profile component rule
        # answers the same on any host: on a Windows host the
        # fixture folders sit under the real profile temp
        # folder, which would fire that rule on its own.
        home = self.tmp / "home"
        home.mkdir()
        patcher = mock.patch.object(
            Path, "home", classmethod(lambda cls: home))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_setup_refuses_a_temp_folder(self):
        game = self.make_game()
        self.plant_game_link()
        temp_root = self.tmp / "Temp"
        base = temp_root / "forgehand"
        # the package DLL for that base sits next to it, so
        # the refusal below is the temp guard's, not the
        # missing DLL check's
        temp_root.mkdir(parents=True, exist_ok=True)
        (temp_root / "dxgi.dll").write_bytes(b"stand-in dll")
        with mock.patch.object(sys, "platform", "win32"), \
                mock.patch.object(
                    firstrun, "_temp_folder_roots",
                    return_value=[temp_root]):
            result = firstrun.setup_first_run(
                game, FORGE_REL, base_dir=base,
                desktop=self.desktop)
        self.assertFalse(result.ok)
        self.assertIn("temporary folder", result.message)
        self.assertIn("extract the zip", result.message)
        # nothing was written anywhere
        self.assertIsNone(firstrun.read_config(base))
        self.assertFalse((game / "dxgi.dll").exists())
        self.assertFalse((game / "forgehand").exists())
        self.assertEqual(self.fake.updates, [])

    def test_setup_refuses_a_temp_component_under_the_profile(self):
        game = self.make_game()
        self.plant_game_link()
        home = self.tmp / "profile"
        base = home / "Downloads" / "Temp" / "forgehand"
        with mock.patch.object(sys, "platform", "win32"), \
                mock.patch.object(
                    firstrun, "_temp_folder_roots",
                    return_value=[self.tmp / "system-temp"]), \
                mock.patch.object(
                    Path, "home",
                    classmethod(lambda cls: home)):
            result = firstrun.setup_first_run(
                game, FORGE_REL, base_dir=base,
                desktop=self.desktop)
        self.assertFalse(result.ok)
        self.assertIn("temporary folder", result.message)

    def test_setup_runs_from_a_normal_folder(self):
        game = self.make_game()
        self.plant_game_link()
        with mock.patch.object(sys, "platform", "win32"), \
                mock.patch.object(
                    firstrun, "_temp_folder_roots",
                    return_value=[self.tmp / "Temp"]):
            result = self.setup(game)
        self.assertTrue(result.ok, result.message)


class UnsetupTests(SetupCase):
    def unsetup(self):
        return firstrun.remove_setup(base_dir=self.base,
                                     desktop=self.desktop)

    def test_unsetup_removes_the_dll_and_the_record(self):
        game = self.make_game()
        self.plant_game_link()
        self.assertTrue(self.setup(game).ok)
        strays = [self.desktop / "keep.txt",
                  self.base / "keep.txt",
                  game / "keep.txt"]
        for stray in strays:
            stray.write_text("keep me", encoding="utf-8")
        result = self.unsetup()
        self.assertTrue(result.ok, result.message)
        self.assertFalse((game / "dxgi.dll").exists())
        self.assertIsNone(firstrun.read_config(self.base))
        # unsetup undoes the wiring only: the installed
        # program folder and the data folder stay as they are
        self.assertTrue((game / "forgehand").is_dir())
        self.assertTrue(
            (game / "ForgeHandData" / "cleanup.json").exists())
        for stray in strays:
            self.assertEqual(stray.read_text(encoding="utf-8"),
                             "keep me")

    def test_unsetup_leaves_a_foreign_dll(self):
        # The DLL in the game folder no longer matches the
        # recorded hash: it may not be ForgeHand's anymore,
        # so unsetup leaves it and says so. The record stays
        # too: its DLL hash is the only proof a later removal
        # could ever check that file against, so deleting
        # the record would strand the DLL for good.
        game = self.make_game()
        self.plant_game_link()
        self.assertTrue(self.setup(game).ok)
        (game / "dxgi.dll").write_bytes(b"a changed dll")
        result = self.unsetup()
        self.assertTrue(result.ok, result.message)
        self.assertIn("left in place", result.message)
        self.assertIn("setup record was kept", result.message)
        self.assertEqual((game / "dxgi.dll").read_bytes(),
                         b"a changed dll")
        self.assertIsNotNone(firstrun.read_config(self.base))
        # and the kept record is what lets a later unsetup
        # finish once the file is dealt with
        (game / "dxgi.dll").unlink()
        result = self.unsetup()
        self.assertTrue(result.ok, result.message)
        self.assertIsNone(firstrun.read_config(self.base))

    def test_unsetup_leaves_a_disabled_dll_without_the_marker(self):
        # A dxgi.dll.forgehand-disabled file that does not
        # carry ForgeHand's marker is not identified as
        # ForgeHand's by any route, so unsetup leaves it in
        # place and says so, where a marker carrying one is
        # removed as ForgeHand's own leftover.
        game = self.make_game()
        self.plant_game_link()
        self.assertTrue(self.setup(game).ok)
        disabled = game / firstrun.DISABLED_DLL_NAME
        disabled.write_bytes(b"some other tool's file")
        result = self.unsetup()
        self.assertTrue(result.ok, result.message)
        self.assertTrue(disabled.exists())
        self.assertEqual(disabled.read_bytes(),
                         b"some other tool's file")
        self.assertIn("left in place", result.message)
        # ForgeHand's own disabled DLL (it carries the
        # marker) is removed by the same path
        self.assertTrue(self.setup(game).ok)
        disabled.write_bytes(self.dll_bytes)
        result = self.unsetup()
        self.assertTrue(result.ok, result.message)
        self.assertFalse(disabled.exists())

    def test_unsetup_undoes_1x_wiring(self):
        game = self.make_game()
        link, copy_path, _data = self.plant_legacy_install(game)
        result = self.unsetup()
        self.assertTrue(result.ok, result.message)
        self.assertEqual(link.read_bytes(),
                         copy_path.read_bytes())
        self.assertFalse(self.launcher_for(game).exists())
        self.assertIsNone(firstrun.read_config(self.base))

    def test_unsetup_when_not_set_up(self):
        result = self.unsetup()
        self.assertTrue(result.ok, result.message)
        self.assertIn("not set up", result.message)

    def test_unsetup_with_damaged_config_removes_nothing(self):
        game = self.make_game()
        self.plant_game_link()
        self.assertTrue(self.setup(game).ok)
        firstrun.config_path(self.base).write_bytes(b"damaged")
        result = self.unsetup()
        self.assertFalse(result.ok)
        self.assertTrue(firstrun.config_path(self.base).exists())
        self.assertTrue((game / "dxgi.dll").exists())

    def test_unsetup_removes_a_version_1_shortcut(self):
        game = self.make_game()
        old_link = self.desktop / firstrun.OLD_SHORTCUT_FILE
        old_link.write_bytes(b"the version 1.0 shortcut")
        firstrun.write_config(self.base, {
            "version": 1, "game_dir": str(game),
            "forge": FORGE_REL, "data_dir": None,
            "shortcut": str(old_link)})
        result = self.unsetup()
        self.assertTrue(result.ok, result.message)
        self.assertFalse(old_link.exists())
        self.assertIsNone(firstrun.read_config(self.base))

    def test_unsetup_leaves_a_launcher_the_user_replaced(self):
        # A 1.x record whose launcher file was replaced by
        # something of the user's own: the file is not
        # ForgeHand's (no marker), so the undo leaves it and
        # still removes the record.
        game = self.make_game()
        launcher = self.launcher_for(game)
        launcher.write_bytes(
            "the user replaced this file".encode("utf-8"))
        firstrun.write_config(self.base, {
            "version": 2, "game_dir": str(game),
            "forge": FORGE_REL, "data_dir": None,
            "launcher": str(launcher), "shortcut": None,
            "shortcut_copy": None})
        result = self.unsetup()
        self.assertTrue(result.ok, result.message)
        self.assertTrue(launcher.exists())
        self.assertEqual(
            launcher.read_bytes(),
            "the user replaced this file".encode("utf-8"))
        self.assertIsNone(firstrun.read_config(self.base))

class CleanupRecordTests(SetupCase):
    """The cleanup record is a joint product: setup writes
    the shortcut and launch fields, the handler keeps the
    forge list in step with its journals. These tests run a
    real handler over a fixture forge and read the record the
    launcher's removal path would work from."""

    def setUp(self):
        super().setUp()
        from test_forgehand import build_fixture_forge
        self.game = self.tmp / "realgame"
        self.forge_file = self.game / FORGE_REL
        self.forge_file.parent.mkdir(parents=True)
        build_fixture_forge(self.forge_file)
        self.vanilla_bytes = self.forge_file.read_bytes()
        self.data = self.tmp / "data"

    def payload(self):
        from test_forgehand import mod_payload
        mods = self.tmp / "mods"
        mods.mkdir(exist_ok=True)
        path = mods / "0001_-_ACVI_Test_A.data"
        path.write_bytes(mod_payload({111: b"CHANGED" * 20}))
        return path

    def apply_mods(self):
        from forgehand.handler import Handler
        handler = Handler(self.game, FORGE_REL, self.data)
        result = handler.apply([self.payload()])
        self.assertTrue(result.ok, result.message)

    def read_record(self):
        from forgehand.handler import read_cleanup_record
        return read_cleanup_record(self.data)

    def test_apply_fills_the_forge_list(self):
        from forgehand.handler import sha256_file
        self.plant_game_link()
        result = self.setup(self.game, data_dir=self.data)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(self.read_record()["forges"], [])
        self.apply_mods()
        self.assertNotEqual(self.forge_file.read_bytes(),
                            self.vanilla_bytes)
        record = self.read_record()
        # setup's fields survived the handler's rewrite, and
        # the record carries the 2.0.0 format version the DLL
        # checks before it trusts the record's shape
        self.assertEqual(record["version"], 2)
        self.assertEqual(record["game_dir"], str(self.game))
        self.assertEqual(record["dll"],
                         str(self.game / "dxgi.dll"))
        self.assertEqual(len(record["forges"]), 1)
        entry = record["forges"][0]
        self.assertEqual(entry["forge"], FORGE_REL)
        self.assertEqual(entry["game_file"], str(self.forge_file))
        self.assertEqual(entry["vanilla_sha256"],
                         hashlib.sha256(
                             self.vanilla_bytes).hexdigest())
        backup = Path(entry["backup"])
        self.assertTrue(backup.exists())
        self.assertEqual(sha256_file(backup),
                         entry["vanilla_sha256"])

    def test_setup_after_apply_keeps_the_forge_list(self):
        self.apply_mods()
        record = self.read_record()
        self.assertEqual(len(record["forges"]), 1)
        self.assertNotIn("dll", record)
        self.plant_game_link()
        result = self.setup(self.game, data_dir=self.data)
        self.assertTrue(result.ok, result.message)
        record = self.read_record()
        self.assertEqual(len(record["forges"]), 1)
        self.assertEqual(record["dll"],
                         str(self.game / "dxgi.dll"))
        self.assertNotIn("shortcut_file", record)

    def test_restore_keeps_the_forge_listed(self):
        from forgehand.handler import Handler
        self.apply_mods()
        result = Handler(self.game, FORGE_REL, self.data).restore()
        self.assertTrue(result.ok, result.message)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.vanilla_bytes)
        # the forge stays in the record after a restore: the
        # removal path restores it again from the same backup,
        # which is a verified no-op, and only then deletes
        # the data folder the backup lives in
        record = self.read_record()
        self.assertEqual(len(record["forges"]), 1)
        self.assertEqual(record["forges"][0]["forge"], FORGE_REL)

    def test_record_marks_a_restored_forge_with_no_build(self):
        # The record contract the DLL's absence path reads:
        # after a restore, the forge's entry names no build
        # in place (applied_sha256 is the empty string), so
        # the DLL knows the game file should hold the vanilla
        # bytes and nothing of ForgeHand's is outstanding.
        from forgehand.handler import Handler
        self.plant_game_link()
        result = self.setup(self.game, data_dir=self.data)
        self.assertTrue(result.ok, result.message)
        self.apply_mods()
        entry = self.read_record()["forges"][0]
        self.assertNotEqual(entry["applied_sha256"], "")
        result = Handler(self.game, FORGE_REL, self.data).restore()
        self.assertTrue(result.ok, result.message)
        record = self.read_record()
        self.assertEqual(record["version"], 2)
        entry = record["forges"][0]
        self.assertEqual(entry["applied_sha256"], "")
        self.assertEqual(entry["state"], "idle")
        self.assertEqual(entry["vanilla_sha256"],
                         hashlib.sha256(
                             self.vanilla_bytes).hexdigest())

    def test_the_record_lives_in_the_data_folder(self):
        # the whole design in one check: the record and the
        # backups are in the data folder, so deleting the
        # program folder (the config goes with it) leaves the
        # DLL's absence path everything it needs
        self.plant_game_link()
        result = self.setup(self.game, data_dir=self.data)
        self.assertTrue(result.ok, result.message)
        self.apply_mods()
        shutil.rmtree(self.base)
        self.assertIsNone(firstrun.read_config(self.base))
        record = self.read_record()
        self.assertEqual(len(record["forges"]), 1)
        self.assertTrue(Path(record["forges"][0]["backup"])
                        .exists())
        self.assertTrue((self.game / "dxgi.dll").exists())

    def test_cleanup_record_file_bytes_are_exact(self):
        # The launcher scans this file as text, and its
        # format is pinned (see write_cleanup_record). The
        # bytes on disk must be exactly what json.dumps
        # produced on any system: a text mode write on
        # Windows would translate the \n characters to \r\n.
        # The launcher also opens the file as system ANSI
        # text, so the record must be plain ASCII throughout:
        # a non-ASCII game folder name travels as an escape
        # (backslash, u, four hex digits), which the
        # launcher's scanner decodes, never as raw UTF-8 bytes.
        import json
        from forgehand.handler import write_cleanup_record
        record = {"version": 1,
                  "game_dir": "C:/Games/παιχνίδι",
                  "forges": []}
        write_cleanup_record(self.data, record)
        raw = (self.data / "cleanup.json").read_bytes()
        self.assertEqual(
            raw, json.dumps(record, indent=2,
                            ensure_ascii=True).encode("utf-8"))
        self.assertTrue(all(byte < 128 for byte in raw))

    def test_the_record_matches_the_dlls_text_format(self):
        # The DLL reads cleanup.json with a structural
        # parser: it checks the top level shape and the
        # record version, looks each forge entry's fields up
        # by name in any order, and validates the hashes by
        # shape. Field order and formatting are not part of
        # that contract; the field names, the string shapes,
        # the hash shapes and the version are. This test
        # walks a record the real setup and a real apply
        # produced field by field against the JSON the
        # writer meant to write, so a change to the writer's
        # field names or value shapes fails here instead of
        # silently breaking the removal on a user's machine.
        import json
        from forgehand.handler import sha256_file
        self.plant_game_link()
        result = self.setup(self.game, data_dir=self.data)
        self.assertTrue(result.ok, result.message)
        self.apply_mods()
        # bytes and an explicit decode, never a text mode
        # read: the scan below works on the file's exact text
        text = (self.data / "cleanup.json").read_bytes() \
            .decode("utf-8")
        record = json.loads(text)

        def scan(text, key, start=0):
            needle = f'"{key}": "'
            p = text.find(needle, start)
            self.assertNotEqual(p, -1, f"key {key} not found")
            p += len(needle)
            i = p
            while i < len(text):
                ch = text[i]
                if ch == "\\":
                    i += 2
                elif ch == '"':
                    break
                else:
                    i += 1
            return json.loads(f'"{text[p:i]}"'), i + 1

        value, _ = scan(text, "game_dir")
        self.assertEqual(value, record["game_dir"])
        value, _ = scan(text, "data_dir")
        self.assertEqual(value, record["data_dir"])
        value, _ = scan(text, "dll")
        self.assertEqual(value, record["dll"])
        pos = 0
        self.assertEqual(len(record["forges"]), 1)
        for entry in record["forges"]:
            game_file, pos = scan(text, "game_file", pos)
            backup, pos = scan(text, "backup", pos)
            vanilla, pos = scan(text, "vanilla_sha256", pos)
            applied, pos = scan(text, "applied_sha256", pos)
            self.assertEqual(game_file, entry["game_file"])
            self.assertEqual(backup, entry["backup"])
            self.assertEqual(vanilla, entry["vanilla_sha256"])
            self.assertEqual(applied, entry["applied_sha256"])
            # after an apply, the recorded build is the file
            # now in the game folder
            self.assertEqual(applied, sha256_file(self.forge_file))
            self.assertEqual(entry["state"], "applied")

    def test_a_program_run_clears_the_absence_mark(self):
        from forgehand.handler import ABSENT_MARK_NAME, Handler
        self.apply_mods()
        mark = self.data / ABSENT_MARK_NAME
        mark.write_text("the program was missing",
                        encoding="utf-8")
        handler = Handler(self.game, FORGE_REL, self.data)
        result = handler.sync(self.tmp / "no-mods-here")
        self.assertTrue(result.ok, result.message)
        self.assertFalse(mark.exists())


class CliTests(SetupCase):
    def run_cli(self, argv):
        with mock.patch.object(firstrun, "program_dir",
                               lambda: self.base), \
                mock.patch.object(firstrun, "desktop_dir",
                                  lambda: self.desktop):
            return cli_main(argv)

    def run_cli_captured(self, argv):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = self.run_cli(argv)
        return rc, out.getvalue()

    def make_real_game(self):
        from test_forgehand import build_fixture_forge
        game = self.tmp / "realgame"
        forge = game / FORGE_REL
        forge.parent.mkdir(parents=True)
        build_fixture_forge(forge)
        return game

    def payload_file(self):
        from test_forgehand import mod_payload
        mods = self.tmp / "mods"
        mods.mkdir(exist_ok=True)
        path = mods / "0001_-_ACVI_Test_A.data"
        path.write_bytes(mod_payload({111: b"CHANGED" * 20}))
        return path

    def patch_candidates(self, epic=(), ubisoft=()):
        for name, found in (
                ("_epic_install_candidates", epic),
                ("_ubisoft_install_candidates", ubisoft)):
            patcher = mock.patch.object(
                firstrun, name, return_value=list(found))
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_setup_and_unsetup_commands(self):
        game = self.make_game()
        link = self.plant_game_link()
        rc = self.run_cli(["--game", str(game), "--forge", FORGE_REL,
                           "setup"])
        self.assertEqual(rc, 0)
        config = firstrun.read_config(self.base)
        self.assertEqual(config["game_dir"], str(game))
        self.assertTrue((game / "dxgi.dll").exists())
        self.assertEqual(self.fake.props[str(link)],
                         ORIGINAL_PROPS)
        rc = self.run_cli(["unsetup"])
        self.assertEqual(rc, 0)
        self.assertIsNone(firstrun.read_config(self.base))
        self.assertFalse((game / "dxgi.dll").exists())
        self.assertEqual(self.fake.props[str(link)],
                         ORIGINAL_PROPS)

    def test_uninstall_restores_and_removes_the_setup(self):
        game = self.make_real_game()
        link = self.plant_game_link()
        vanilla = (game / FORGE_REL).read_bytes()
        self.assertEqual(
            self.run_cli(["--game", str(game), "setup"]), 0)
        self.assertEqual(
            self.run_cli(["--game", str(game), "apply", "--mod",
                          str(self.payload_file())]), 0)
        self.assertNotEqual((game / FORGE_REL).read_bytes(),
                            vanilla)
        rc, out = self.run_cli_captured(["uninstall"])
        self.assertEqual(rc, 0, out)
        # the forge is back to the vanilla bytes, and the
        # install is gone: no record, no DLL, no installed
        # program folder, and ForgeHand's state files in the
        # data folder deleted (the Mods folder stays)
        self.assertEqual((game / FORGE_REL).read_bytes(),
                         vanilla)
        self.assertIsNone(firstrun.read_config(self.base))
        self.assertFalse((game / "dxgi.dll").exists())
        self.assertFalse((game / "forgehand").exists())
        data = game / "ForgeHandData"
        self.assertFalse((data / "cleanup.json").exists())
        self.assertFalse((data / "backup").exists())
        # the desktop shortcut was never ForgeHand's to touch
        self.assertEqual(self.fake.props[str(link)],
                         ORIGINAL_PROPS)

    def test_uninstall_keeps_the_users_payloads(self):
        # The payload files in the data folder's Mods folder
        # are the user's, and uninstall never deletes them,
        # even as it deletes ForgeHand's own state around them.
        game = self.make_real_game()
        self.plant_game_link()
        self.assertEqual(
            self.run_cli(["--game", str(game), "setup"]), 0)
        payload = game / "ForgeHandData" / "Mods" \
            / "0001_-_ACVI_Test_A.data"
        payload.parent.mkdir(parents=True, exist_ok=True)
        payload.write_bytes(b"the user's payload")
        rc, out = self.run_cli_captured(["uninstall"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(payload.read_bytes(),
                         b"the user's payload")

    def test_uninstall_leaves_a_foreign_dll(self):
        # The DLL cannot be verified as ForgeHand's, so it
        # is left, the record is kept, and the uninstall
        # stops before wiping the state files: it reports
        # itself not fully done instead of stranding the DLL
        # with no record left to remove it by.
        game = self.make_real_game()
        self.plant_game_link()
        self.assertEqual(
            self.run_cli(["--game", str(game), "setup"]), 0)
        (game / "dxgi.dll").write_bytes(b"a changed dll")
        rc, out = self.run_cli_captured(["uninstall"])
        self.assertEqual(rc, 1, out)
        self.assertIn("left in place", out)
        self.assertIn("not fully uninstalled", out)
        self.assertEqual((game / "dxgi.dll").read_bytes(),
                         b"a changed dll")
        self.assertIsNotNone(firstrun.read_config(self.base))
        self.assertTrue(
            (game / "ForgeHandData" / "cleanup.json").exists())

    def test_uninstall_stops_when_a_forge_cannot_be_put_back(self):
        game = self.make_real_game()
        self.plant_game_link()
        self.assertEqual(
            self.run_cli(["--game", str(game), "setup"]), 0)
        self.assertEqual(
            self.run_cli(["--game", str(game), "apply", "--mod",
                          str(self.payload_file())]), 0)
        # the game was updated or repaired: the forge now
        # matches neither the recorded original nor the build
        # ForgeHand put in place, so the restore refuses and
        # the uninstall must stop before undoing anything
        (game / FORGE_REL).write_bytes(b"updated game bytes")
        rc, out = self.run_cli_captured(["uninstall"])
        self.assertEqual(rc, 1)
        self.assertIn("uninstall stopped", out)
        self.assertIsNotNone(firstrun.read_config(self.base))
        self.assertTrue((game / "dxgi.dll").exists())
        self.assertTrue((game / "forgehand").is_dir())
        self.assertEqual((game / FORGE_REL).read_bytes(),
                         b"updated game bytes")

    def test_uninstall_after_setup_only(self):
        # Nothing was ever applied: the restore has nothing
        # to do, and the undo still goes ahead.
        game = self.make_game()
        self.plant_game_link()
        self.assertEqual(
            self.run_cli(["--game", str(game), "setup"]), 0)
        rc, out = self.run_cli_captured(["uninstall"])
        self.assertEqual(rc, 0, out)
        self.assertIsNone(firstrun.read_config(self.base))
        self.assertFalse((game / "dxgi.dll").exists())
        self.assertFalse((game / "forgehand").exists())

    def test_uninstall_when_never_set_up(self):
        rc, out = self.run_cli_captured(["uninstall"])
        self.assertEqual(rc, 1)
        self.assertIn("not set up", out)
        self.assertIsNone(firstrun.read_config(self.base))

    def test_setup_detects_the_game_and_asks(self):
        game = self.make_game()
        self.plant_game_link()
        self.patch_candidates(epic=[str(game)])
        with mock.patch("builtins.input", return_value=""):
            rc, out = self.run_cli_captured(["setup"])
        self.assertEqual(rc, 0, out)
        self.assertIn(str(game), out)
        config = firstrun.read_config(self.base)
        self.assertEqual(config["game_dir"], str(game))

    def test_setup_detection_declined_changes_nothing(self):
        game = self.make_game()
        self.patch_candidates(epic=[str(game)])
        with mock.patch("builtins.input", return_value="n"):
            rc, out = self.run_cli_captured(["setup"])
        self.assertEqual(rc, 1)
        self.assertIsNone(firstrun.read_config(self.base))
        self.assertFalse((game / "dxgi.dll").exists())

    def test_setup_detection_counts_a_folder_named_twice_once(self):
        game = self.make_game()
        self.plant_game_link()
        self.patch_candidates(epic=[str(game)],
                              ubisoft=[str(game)])
        with mock.patch("builtins.input", return_value=""):
            rc, out = self.run_cli_captured(["setup"])
        self.assertEqual(rc, 0, out)
        config = firstrun.read_config(self.base)
        self.assertEqual(config["game_dir"], str(game))

    def test_setup_detection_refuses_two_candidates(self):
        one = self.make_game("game-one")
        two = self.make_game("game-two")
        self.patch_candidates(epic=[str(one)],
                              ubisoft=[str(two)])
        rc, out = self.run_cli_captured(["setup"])
        self.assertEqual(rc, 1)
        self.assertIn(str(one), out)
        self.assertIn(str(two), out)
        self.assertIsNone(firstrun.read_config(self.base))

    def test_setup_detection_skips_a_folder_that_is_not_the_game(self):
        # A folder a launcher names that holds neither the
        # game program nor the dlc_14 forge is not offered:
        # as far as setup is concerned, nothing was found.
        bare = self.tmp / "some-other-game"
        bare.mkdir()
        self.patch_candidates(epic=[str(bare)])
        rc, out = self.run_cli_captured(["setup"])
        self.assertEqual(rc, 1)
        self.assertIn("--game", out)
        self.assertIsNone(firstrun.read_config(self.base))

    def test_no_arguments_reports_the_recorded_setup(self):
        game = self.make_game()
        self.plant_game_link()
        self.assertEqual(
            self.run_cli(["--game", str(game), "setup"]), 0)
        with mock.patch("builtins.input", return_value=""):
            rc, out = self.run_cli_captured([])
        self.assertEqual(rc, 0, out)
        self.assertIn(str(game), out)
        self.assertIn("dxgi.dll", out)
        self.assertIn("forgehand uninstall", out)
        self.assertNotIn("shortcut", out.lower())

    def test_no_arguments_runs_setup_when_nothing_is_recorded(self):
        game = self.make_game()
        self.plant_game_link()
        self.patch_candidates(epic=[str(game)])
        answers = iter(["", ""])
        with mock.patch(
                "builtins.input",
                side_effect=lambda prompt="": next(answers)):
            rc, out = self.run_cli_captured([])
        self.assertEqual(rc, 0, out)
        config = firstrun.read_config(self.base)
        self.assertEqual(config["game_dir"], str(game))

    def test_setup_command_needs_a_game_folder(self):
        # No --game: setup looks for the game folder first
        # (see DetectSetupTests). With both candidate sources
        # finding nothing, it stops and says to pass --game.
        with mock.patch.object(
                firstrun, "_epic_install_candidates",
                return_value=[]), \
                mock.patch.object(
                    firstrun, "_ubisoft_install_candidates",
                    return_value=[]):
            out = io.StringIO()
            with redirect_stdout(out):
                rc = self.run_cli(["setup"])
        self.assertEqual(rc, 1)
        self.assertIn("--game", out.getvalue())
        self.assertIsNone(firstrun.read_config(self.base))

    def test_cli_tolerates_a_stream_without_reconfigure(self):
        # A captured stream, like the ones tests and tools
        # substitute for the console, has no reconfigure
        # method. The CLI must skip it and carry on, not die
        # before it has done anything.
        class BareStream:
            def __init__(self):
                self.chunks = []

            def write(self, text):
                self.chunks.append(text)
                return len(text)

            def flush(self):
                pass

        fake = BareStream()
        with mock.patch.object(sys, "stdout", fake):
            rc = self.run_cli(["status"])
        self.assertEqual(rc, 2)
        self.assertIn("the game folder is needed",
                      "".join(fake.chunks))

    def test_cli_switches_the_console_streams_to_utf8(self):
        # A real console stream starts in the console code
        # page, which cannot represent every character a game
        # path can contain; printing one would kill the frozen
        # program with a UnicodeEncodeError. Main reconfigures
        # the streams to UTF-8 with replacement first.
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="cp1252",
                                  errors="strict")
        with mock.patch.object(sys, "stdout", stream):
            rc = self.run_cli(["status"])
        self.assertEqual(rc, 2)
        self.assertEqual(stream.encoding, "utf-8")
        self.assertEqual(stream.errors, "replace")

    def test_command_without_game_or_setup_is_a_usage_error(self):
        self.assertEqual(self.run_cli(["status"]), 2)

    def test_launch_uses_the_recorded_game_folder(self):
        from test_forgehand import build_fixture_forge, mod_payload
        game = self.tmp / "realgame"
        forge_file = game / FORGE_REL
        forge_file.parent.mkdir(parents=True)
        build_fixture_forge(forge_file)
        original = forge_file.read_bytes()
        mods = self.tmp / "mods"
        mods.mkdir()
        (mods / "0001_-_ACVI_Test_A.data").write_bytes(
            mod_payload({111: b"CHANGED" * 20}))
        rc = self.run_cli(["--game", str(game), "--forge", FORGE_REL,
                           "--data-dir", str(self.tmp / "data"),
                           "setup"])
        self.assertEqual(rc, 0)
        # no --game here: the recorded folder is used
        rc = self.run_cli(["launch", "--mods", str(mods),
                           "--no-launch"])
        self.assertEqual(rc, 0)
        self.assertNotEqual(forge_file.read_bytes(), original)

    def test_sync_command_applies_restores_and_reports(self):
        # The DLL contract: sync performs the multi-forge
        # sync and nothing else. A changed mod set rebuilds,
        # an emptied Mods folder restores, and an unchanged
        # set is a no-op; every one of those exits 0.
        from test_forgehand import build_fixture_forge, mod_payload
        game = self.make_real_game()
        self.plant_game_link()
        vanilla = (game / FORGE_REL).read_bytes()
        self.assertEqual(
            self.run_cli(["--game", str(game), "setup"]), 0)
        mods = game / "ForgeHandData" / "Mods"
        mods.mkdir(parents=True, exist_ok=True)
        payload = mods / "0001_-_ACVI_Test_A.data"
        payload.write_bytes(mod_payload({111: b"CHANGED" * 20}))
        rc, out = self.run_cli_captured(["sync"])
        self.assertEqual(rc, 0, out)
        self.assertNotEqual((game / FORGE_REL).read_bytes(),
                            vanilla)
        built = (game / FORGE_REL).read_bytes()
        rc, out = self.run_cli_captured(["sync"])
        self.assertEqual(rc, 0, out)
        self.assertEqual((game / FORGE_REL).read_bytes(), built)
        payload.unlink()
        rc, out = self.run_cli_captured(["sync"])
        self.assertEqual(rc, 0, out)
        self.assertEqual((game / FORGE_REL).read_bytes(),
                         vanilla)

    def test_sync_command_failure_exits_one(self):
        # A forge that matches neither the recorded original
        # nor the recorded build fails the sync, and the exit
        # code is what the DLL acts on: nonzero, game stopped.
        game = self.make_real_game()
        self.plant_game_link()
        self.assertEqual(
            self.run_cli(["--game", str(game), "setup"]), 0)
        self.assertEqual(
            self.run_cli(["--game", str(game), "apply", "--mod",
                          str(self.payload_file())]), 0)
        (game / FORGE_REL).write_bytes(b"updated game bytes")
        rc, out = self.run_cli_captured(["sync"])
        self.assertEqual(rc, 1)
        self.assertIn("sync failed", out)
        self.assertEqual((game / FORGE_REL).read_bytes(),
                         b"updated game bytes")

    def test_sync_command_under_a_held_lock_exits_three(self):
        # The other half of the DLL contract: two game
        # processes starting together both run a sync, and
        # the one that finds the run lock held by the live
        # first sync stands down with exit 3, which the DLL
        # treats as "the game may start", not as a failure.
        # Both sync routes (every forge, and one named forge)
        # answer the same way.
        game = self.make_real_game()
        self.plant_game_link()
        self.assertEqual(
            self.run_cli(["--game", str(game), "setup"]), 0)
        data = game / "ForgeHandData"
        lock = RunLock(data)
        lock.acquire()
        try:
            rc, out = self.run_cli_captured(["sync"])
            self.assertEqual(rc, 3, out)
            self.assertIn("another ForgeHand sync is already "
                          "running", out)
            self.assertIn("standing down", out)
            self.assertNotIn("sync failed", out)
            rc, out = self.run_cli_captured(
                ["--forge", FORGE_REL, "sync"])
            self.assertEqual(rc, 3, out)
            self.assertIn("standing down", out)
            # the log carries the standing down line too
            log = (data / "forgehand.log").read_text(
                encoding="utf-8")
            self.assertIn("another ForgeHand sync is already "
                          "running, so this sync is standing "
                          "down", log)
        finally:
            lock.release()

    def test_launch_command_under_a_held_lock_exits_three(self):
        # Launch shares the sync result with sync, so the
        # already running case has one meaning in both
        # commands: exit 3 and the standing down message,
        # with launch adding that the game was not launched.
        # (Before the fix, launch mapped the same result to
        # exit 1 and "launch stopped".)
        game = self.make_real_game()
        self.plant_game_link()
        self.assertEqual(
            self.run_cli(["--game", str(game), "setup"]), 0)
        data = game / "ForgeHandData"
        lock = RunLock(data)
        lock.acquire()
        try:
            rc, out = self.run_cli_captured(
                ["launch", "--no-launch"])
            self.assertEqual(rc, 3, out)
            self.assertIn("another ForgeHand sync is already "
                          "running", out)
            self.assertIn("standing down", out)
            self.assertIn("the game was not launched", out)
            self.assertNotIn("launch stopped", out)
        finally:
            lock.release()

    def test_sync_command_takes_over_a_stale_lock(self):
        # A lock left behind by a run that stopped is stale,
        # not held: the sync takes it over and runs, and the
        # exit code is the sync's own result (here a real
        # apply, exit 0), never the standing down code.
        from test_forgehand import mod_payload
        game = self.make_real_game()
        self.plant_game_link()
        vanilla = (game / FORGE_REL).read_bytes()
        self.assertEqual(
            self.run_cli(["--game", str(game), "setup"]), 0)
        mods = game / "ForgeHandData" / "Mods"
        mods.mkdir(parents=True, exist_ok=True)
        (mods / "0001_-_ACVI_Test_A.data").write_bytes(
            mod_payload({111: b"CHANGED" * 20}))
        data = game / "ForgeHandData"
        stale = time.time() - LOCK_STALE_SECONDS - 60
        (data / LOCK_NAME).write_text(f"{stale}\n",
                                      encoding="ascii",
                                      newline="")
        rc, out = self.run_cli_captured(["sync"])
        self.assertEqual(rc, 0, out)
        self.assertNotIn("standing down", out)
        self.assertNotEqual((game / FORGE_REL).read_bytes(),
                            vanilla)
        # the taken over lock was released at the end
        self.assertFalse((data / LOCK_NAME).exists())

    def test_sync_command_ordinary_failure_never_exits_three(self):
        # An ordinary sync failure is exit 1, and only the
        # held lock case may ever produce 3: the DLL stops
        # the game on 1 and lets it start on 3, so a failure
        # wearing 3 would launch an unsynced game.
        game = self.make_real_game()
        self.plant_game_link()
        self.assertEqual(
            self.run_cli(["--game", str(game), "setup"]), 0)
        self.assertEqual(
            self.run_cli(["--game", str(game), "apply", "--mod",
                          str(self.payload_file())]), 0)
        (game / FORGE_REL).write_bytes(b"updated game bytes")
        rc, out = self.run_cli_captured(["sync"])
        self.assertEqual(rc, 1)
        self.assertNotEqual(rc, 3)
        self.assertIn("sync failed", out)
        self.assertNotIn("standing down", out)

    def test_explicit_game_wins_over_the_record(self):
        from test_forgehand import build_fixture_forge
        games = []
        for name in ("game-a", "game-b"):
            game = self.tmp / name
            forge_file = game / FORGE_REL
            forge_file.parent.mkdir(parents=True)
            build_fixture_forge(forge_file)
            games.append(game)
        self.assertTrue(self.setup(games[0]).ok)
        out = io.StringIO()
        with redirect_stdout(out):
            rc = self.run_cli(["--game", str(games[1]), "--forge",
                               FORGE_REL, "status"])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn(str(games[1]), text)
        self.assertNotIn(str(games[0]), text)


def _windows_replace(src, dst):
    """os.replace with Windows semantics, for tests: replacing
    a read-only destination raises PermissionError there, where
    the real replace on Linux succeeds because only the
    folder's permissions matter. See the matching helper in
    test_forgehand.py."""
    if os.path.exists(dst) and \
            not (os.stat(dst).st_mode & stat.S_IWRITE):
        raise PermissionError(
            f"destination is read-only: {dst}")
    return _REAL_REPLACE(src, dst)


_REAL_REPLACE = os.replace


class WindowsFileSemanticsTests(unittest.TestCase):
    """Windows file behaviour the Linux filesystem cannot show
    directly, played with stand-ins: replacing or deleting a
    read-only file fails there, the script host child process
    must not inherit standard input, a recorded setup path
    matches the same folder typed in a different case, and a
    launch target Windows cannot open is a message, not a
    crash. Each test names the real-machine failure it stands
    in for."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_config_replaces_a_readonly_config(self):
        base = self.tmp / "program"
        firstrun.write_config(base, {"version": 2,
                                     "game_dir": "X"})
        config = firstrun.config_path(base)
        config.chmod(stat.S_IREAD)
        try:
            with mock.patch.object(os, "replace",
                                   _windows_replace):
                firstrun.write_config(base, {"version": 2,
                                             "game_dir": "Y"})
        finally:
            config.chmod(stat.S_IREAD | stat.S_IWRITE)
        self.assertEqual(firstrun.read_config(base)["game_dir"],
                         "Y")

    def test_run_vbs_does_not_inherit_standard_input(self):
        # The program is started by the launcher script, whose
        # host has no console of its own; an inherited standard
        # input handle that is missing or invalid can stop
        # cscript from starting at all on Windows. The script
        # never reads input, so it is closed off.
        captured = {}

        def fake_run(cmd, **kwargs):
            captured.update(kwargs)
            return types.SimpleNamespace(
                returncode=0, stdout=b"target=x\r\n", stderr=b"")

        with mock.patch.object(firstrun.subprocess, "run",
                               fake_run):
            out = firstrun._run_vbs(["' a script"])
        self.assertIn("target=x", out)
        self.assertIs(captured.get("stdin"),
                      firstrun.subprocess.DEVNULL)

    def test_remove_old_shortcut_clears_readonly_first(self):
        # A read-only file cannot be unlinked on Windows (on
        # Linux it can), so removing the version 1.0 shortcut
        # has to clear the flag first, like the other shortcut
        # removals do.
        desktop = self.tmp / "desktop"
        desktop.mkdir()
        link = desktop / firstrun.OLD_SHORTCUT_FILE
        link.write_bytes(b"stand-in shortcut")
        with mock.patch.object(firstrun, "clear_readonly") as clr:
            firstrun._remove_old_shortcut(
                self.tmp, desktop, {"shortcut": str(link)})
        self.assertFalse(link.exists())
        self.assertIn(mock.call(link), clr.call_args_list)

    def test_unsetup_clears_readonly_before_deleting_config(self):
        base = self.tmp / "program"
        firstrun.write_config(base, {
            "version": firstrun.CONFIG_VERSION,
            "game_dir": "X", "forge": FORGE_REL,
            "data_dir": None, "launcher": None,
            "shortcut": None, "shortcut_copy": None})
        config = firstrun.config_path(base)
        desktop = self.tmp / "desktop"
        desktop.mkdir()
        with mock.patch.object(firstrun, "clear_readonly") as clr:
            result = firstrun.remove_setup(base, desktop)
        self.assertTrue(result.ok, result.message)
        self.assertFalse(config.exists())
        self.assertIn(mock.call(config), clr.call_args_list)

    def test_same_settings_matches_slash_variants(self):
        existing = {"game_dir": r"C:\Games\Syndicate",
                    "forge": FORGE_REL, "data_dir": None}
        self.assertTrue(firstrun._same_settings(
            existing, Path("C:/Games/Syndicate/"), FORGE_REL,
            None))

    def test_same_settings_case_matches_only_on_windows(self):
        # Folders are not case sensitive on Windows: the same
        # game folder typed in a different case than setup
        # recorded is the same setup, not a different one to
        # refuse. Off Windows the case difference is real.
        existing = {"game_dir": r"c:\games\syndicate",
                    "forge": FORGE_REL, "data_dir": None}
        with mock.patch.object(sys, "platform", "linux"):
            self.assertFalse(firstrun._same_settings(
                existing, Path("C:/Games/Syndicate"), FORGE_REL,
                None))
        with mock.patch.object(sys, "platform", "win32"):
            self.assertTrue(firstrun._same_settings(
                existing, Path("C:/Games/Syndicate"), FORGE_REL,
                None))

    def test_same_settings_still_refuses_a_different_folder(self):
        existing = {"game_dir": r"C:\Games\Syndicate",
                    "forge": FORGE_REL, "data_dir": None}
        with mock.patch.object(sys, "platform", "win32"):
            self.assertFalse(firstrun._same_settings(
                existing, Path("C:/Games/Other"), FORGE_REL,
                None))

    def _launch_args(self):
        return types.SimpleNamespace(
            mods=None, no_launch=False,
            launch_target="uplay://launch/1875/0")

    def _launch_handler(self):
        return types.SimpleNamespace(
            data_dir=Path("unused"),
            sync=lambda mods: SyncResult(True, "none",
                                         "the mods are synced"))

    def test_launch_reports_a_target_windows_cannot_open(self):
        # os.startfile exists only on Windows, so no Linux run
        # ever reaches it; when the launch target's handler is
        # not installed it raises, and after a successful sync
        # that has to be a plain message, not a traceback.
        def raiser(target):
            raise OSError("no application is associated")

        out = io.StringIO()
        with mock.patch.object(os, "startfile", raiser,
                               create=True), \
                redirect_stdout(out):
            rc = fh_cli.cmd_launch(self._launch_args(),
                                   self._launch_handler())
        self.assertEqual(rc, 0)
        self.assertIn("start the game yourself",
                      out.getvalue())

    def test_launch_uses_startfile_when_it_works(self):
        opened = []
        out = io.StringIO()
        with mock.patch.object(os, "startfile", opened.append,
                               create=True), \
                redirect_stdout(out):
            rc = fh_cli.cmd_launch(self._launch_args(),
                                   self._launch_handler())
        self.assertEqual(rc, 0)
        self.assertEqual(opened, ["uplay://launch/1875/0"])
        self.assertIn("launched: uplay://launch/1875/0",
                      out.getvalue())


if __name__ == "__main__":
    unittest.main()
