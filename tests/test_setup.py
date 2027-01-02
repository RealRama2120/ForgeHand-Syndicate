"""Tests for the first run setup (forgehand.firstrun) and for
the CLI filling in the game folder from the setup record.

Everything runs in temporary folders: a fake program folder, a
fake desktop, and fake game folders. Reading and editing real
Windows shortcuts is replaced with a stand-in that keeps the
shortcut properties in a dict and writes a marker file, because
the real functions only work on Windows; everything else in
setup runs for real, including the launcher script written
into the game folder and the internet shortcut (.url) handling.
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
from forgehand.handler import SyncResult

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


class CertutilOutputTests(unittest.TestCase):
    """The CleanupHash parsing rule, as expressed in the
    Python port in test_cleanup_sim, pinned against sample
    certutil outputs: the standard success text, the older
    spaced hash line, an uppercase hash, a failure text, and
    empty output. The same rule is pinned a second time
    against the CleanupHash body in the generated script
    itself (LauncherScriptTests), so a script side change
    cannot slip past by leaving the port alone."""

    HASH = ("ba7816bf8f01cfea414140de5dae2223"
            "b00361a396177a9cb410ff61f20015ad")

    def parse(self, out):
        from test_cleanup_sim import cleanup_hash_from_output
        return cleanup_hash_from_output(out)

    def test_standard_success_output(self):
        out = ("SHA256 hash of file C:\\Games\\file.forge:\r\n"
               + self.HASH + "\r\n"
               "CertUtil: -hashfile command completed "
               "successfully.\r\n")
        self.assertEqual(self.parse(out), self.HASH)

    def test_spaced_hash_line(self):
        spaced = " ".join(
            self.HASH[i:i + 2]
            for i in range(0, len(self.HASH), 2))
        out = ("SHA256 hash of file C:\\Games\\file.forge:\r\n"
               + spaced + "\r\n"
               "CertUtil: -hashfile command completed "
               "successfully.\r\n")
        self.assertEqual(self.parse(out), self.HASH)

    def test_uppercase_hash_is_lowercased(self):
        out = ("SHA256 hash of file C:\\Games\\file.forge:\r\n"
               + self.HASH.upper() + "\r\n"
               "CertUtil: -hashfile command completed "
               "successfully.\r\n")
        self.assertEqual(self.parse(out), self.HASH)

    def test_failure_output_has_no_hash(self):
        out = ("CertUtil: -hashfile command FAILED: "
               "0x80070002 (WIN32: 2 ERROR_FILE_NOT_FOUND)\r\n"
               "CertUtil: The system cannot find the file "
               "specified.\r\n")
        self.assertEqual(self.parse(out), "")

    def test_empty_output_has_no_hash(self):
        self.assertEqual(self.parse(""), "")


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


class LauncherScriptTests(unittest.TestCase):
    """The launcher script is a generated file, so its decision
    is tested at the level of the text setup writes: which
    branch runs depends on whether the probe path (the
    ForgeHand program) is on disk."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-vbs-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        self.game.mkdir()
        self.program = self.tmp / "program" / "forgehand.exe"
        self.program.parent.mkdir()
        self.program.write_bytes(b"stand-in program")

    def build_script(self):
        command = (str(self.program), "")
        probe = (str(self.program), False)
        with mock.patch.object(firstrun, "_program_command",
                               lambda: command), \
                mock.patch.object(firstrun, "_program_probe",
                                  lambda: probe):
            return firstrun.build_launcher_script(
                self.game, self.tmp / "program")

    def chosen_branch(self, script):
        """Work out, from the script text and the disk, which
        branch the launcher would take: the lines between the
        If and the Else, or the lines between Else and End If."""
        lines = script.splitlines()
        if_line = next(i for i, line in enumerate(lines)
                       if line.startswith("If fso."))
        else_line = next(i for i, line in enumerate(lines)
                         if line.strip() == "Else")
        end_line = next(i for i, line in enumerate(lines)
                        if i > else_line
                        and line.strip() == "End If")
        match = re.search(r'fso\.FileExists\("([^"]+)"\)',
                          lines[if_line])
        self.assertIsNotNone(match)
        if Path(match.group(1)).exists():
            return lines[if_line + 1:else_line]
        return lines[else_line + 1:end_line]

    def test_launcher_uses_no_reserved_word_as_a_name(self):
        """VBScript refuses to compile a script that uses one
        of its reserved words as a variable name (a variable
        called sub did exactly that on a real machine: the
        script host stopped with "Expected identifier" before
        the launcher ran at all). The suite cannot run the
        script host here, so it scans every name the generated
        script declares against the reserved word list."""
        reserved = {
            "and", "as", "attribute", "begin", "boolean",
            "byref", "byval", "byte", "call", "case", "class",
            "const", "currency", "date", "decimal", "declare",
            "defbool", "defbyte", "defcur", "defdate",
            "defdbl", "defint", "deflng", "defobj", "defsng",
            "defstr", "defvar", "dim", "do", "double", "each",
            "else", "elseif", "empty", "end", "enum", "eqv",
            "error", "event", "execute", "exit", "explicit",
            "false", "for", "friend", "function", "get",
            "global", "goto", "if", "imp", "implements",
            "in", "integer", "is", "lbound", "let", "lock",
            "long", "loop", "me", "mod", "new", "next", "not",
            "nothing", "null", "object", "on", "option", "or",
            "preserve", "private", "property", "public",
            "raiseevent", "redim", "rem", "resume", "select",
            "set", "shared", "single", "static", "step",
            "stop", "string", "sub", "then", "to", "true",
            "type", "ubound", "until", "variant", "wend",
            "while", "with", "withevents", "xor",
        }
        names = set()
        for line in self.build_script().splitlines():
            dim = re.match(r"\s*Dim\s+(.+)$", line)
            if dim:
                for part in dim.group(1).split(","):
                    names.add(part.strip().split("(")[0].strip())
            each = re.match(r"\s*For Each\s+(\w+)\s+In\b", line)
            if each:
                names.add(each.group(1))
            func = re.match(
                r"\s*(?:Function|Sub)\s+(\w+)\s*\(([^)]*)\)",
                line)
            if func:
                names.add(func.group(1))
                for part in func.group(2).split(","):
                    if part.strip():
                        names.add(part.strip())
        self.assertTrue(names)
        offenders = sorted(
            name for name in names
            if name.lower() in reserved)
        self.assertEqual(offenders, [])

    def test_launcher_sets_its_folder_only_when_the_program_is_there(self):
        """The launcher sets its working folder to the folder
        the program lives in, and the script host raises an
        error when that folder does not exist. The assignment
        therefore has to sit inside the branch that runs only
        when the program probe found the program: ahead of the
        check it kills the script on exactly the launches the
        cleanup exists for, with the program folder deleted
        (seen on a real machine as a script host error at the
        assignment line, before the cleanup could run)."""
        lines = self.build_script().splitlines()
        if_line = next(
            i for i, line in enumerate(lines)
            if line.startswith("If fso."))
        cd_lines = [
            i for i, line in enumerate(lines)
            if "CurrentDirectory" in line]
        self.assertEqual(len(cd_lines), 1)
        self.assertGreater(cd_lines[0], if_line)
        run_line = next(
            i for i, line in enumerate(lines)
            if "shell.Run" in line)
        self.assertLess(cd_lines[0], run_line)

    def test_every_assigned_name_is_declared(self):
        """The launcher runs under Option Explicit, so a name
        that is assigned but never declared stops the script
        with "Variable is undefined" the first time that line
        runs, which for the removal paths means the first
        launch after the program is deleted. The suite cannot
        run the script host here, so it checks statically:
        every name assigned anywhere in the generated script
        (plain assignments, Set assignments, For and For Each
        loop variables, assignments after a Then) must be
        declared in its scope, by a Dim there, by the
        procedure's parameter list, by a Dim at the top level,
        or by being a procedure name itself (a function
        assigns to its own name to return a value)."""
        lines = self.build_script().splitlines()
        header = re.compile(
            r"^(?:Function|Sub)\s+(\w+)\s*(?:\(([^)]*)\))?\s*$")
        scopes = []  # (params, [lines]) per procedure
        top = []
        proc_names = set()
        current = None
        for line in lines:
            m = header.match(line.strip())
            if m:
                params = set()
                if m.group(2):
                    params = {p.strip().lower()
                              for p in m.group(2).split(",")
                              if p.strip()}
                current = (params, [])
                scopes.append(current)
                proc_names.add(m.group(1).lower())
                continue
            if line.strip() in ("End Function", "End Sub"):
                current = None
                continue
            (current[1] if current is not None else top).append(
                line)
        scopes.insert(0, (set(), top))

        def declared(scope_lines):
            names = set(proc_names)
            for line in scope_lines:
                dim = re.match(r"\s*Dim\s+(.+)$", line)
                if dim:
                    for part in dim.group(1).split(","):
                        names.add(part.strip().split("(")[0]
                                  .strip().lower())
            return names

        global_declared = declared(top)
        problems = []
        for params, scope_lines in scopes:
            known = global_declared | declared(scope_lines) \
                | params
            for line in scope_lines:
                assigned = []
                m = re.match(
                    r"\s*(?:Set\s+)?([A-Za-z_]\w*)\s*=", line)
                if m:
                    assigned.append(m.group(1))
                m = re.match(
                    r"\s*For\s+(?:Each\s+)?([A-Za-z_]\w*)"
                    r"(?:\s+In\b|\s*=)", line)
                if m:
                    assigned.append(m.group(1))
                m = re.search(
                    r"\bThen\s+(?:Set\s+)?([A-Za-z_]\w*)\s*=",
                    line)
                if m:
                    assigned.append(m.group(1))
                for name in assigned:
                    if name.lower() not in known:
                        problems.append(
                            f"{name} in: {line.strip()}")
        self.assertEqual(problems, [])

    def test_top_level_before_the_probe_cannot_throw(self):
        """Nothing before the program probe may do anything
        that can fail: there is no error handling at the top
        level, so a statement that throws there (the working
        folder assignment did, when the program folder was
        deleted) stops the launcher before either branch can
        run. The only executable lines allowed ahead of the
        probe are the two CreateObject calls for objects that
        are part of Windows itself. The game start gets the
        same protection inside its own Sub: starting the game
        through the recorded route can fail (the Ubisoft
        protocol unregistered, for one), and a failure there
        must never surface as a script error, above all not
        after a removal has already completed."""
        lines = self.build_script().splitlines()
        if_line = next(
            i for i, line in enumerate(lines)
            if line.startswith("If fso."))
        ahead = []
        for line in lines[:if_line]:
            text = line.strip()
            if not text or text.startswith("'"):
                continue
            if text in ("Option Explicit",) \
                    or text.startswith("Dim "):
                continue
            ahead.append(text)
        self.assertEqual(ahead, [
            'Set shell = CreateObject("WScript.Shell")',
            'Set fso = CreateObject('
            '"Scripting.FileSystemObject")',
        ])
        start = self.function_body(
            self.build_script(), "Sub ForgeHandStartGame")
        self.assertLess(
            next(i for i, line in enumerate(start)
                 if "On Error Resume Next" in line),
            next(i for i, line in enumerate(start)
                 if "ShellExecute" in line))

    def test_cleanup_value_marks_past_the_end_when_not_found(self):
        """CleanupRun walks the record's forge entries by
        chaining searches: each lookup hands the next one the
        position just past the value it found. A lookup that
        finds nothing must report a position past the end of
        the text, so the next search finds nothing either and
        the walk ends. Reporting position 0 instead would
        restart the walk at the first forge on every pass and
        the removal would hang in that loop forever, on the
        first launch after the program was deleted."""
        body = "\n".join(self.function_body(
            self.build_script(), "Function CleanupValue"))
        self.assertIn("endAt = Len(text) + 1", body)
        self.assertNotIn("endAt = 0", body)

    def function_body(self, script, header):
        """The lines of one function or sub in the script,
        from its header line to its End line."""
        lines = script.splitlines()
        start = next(i for i, line in enumerate(lines)
                     if line.startswith(header))
        end = next(i for i, line in enumerate(lines)
                   if i > start and line.strip() in (
                       "End Function", "End Sub"))
        return lines[start:end + 1]

    def test_script_runs_the_sync_when_the_program_is_there(self):
        script = self.build_script()
        self.assertIn(firstrun.LAUNCHER_MARKER, script)
        branch = self.chosen_branch(script)
        text = "\n".join(branch)
        self.assertIn("shell.Run", text)
        self.assertIn("--game", text)
        self.assertIn("launch", text)
        self.assertIn(str(self.program), text)
        self.assertNotIn("ForgeHandCleanup", text)

    def test_script_falls_back_when_the_program_is_gone(self):
        script = self.build_script()
        # the user deletes the ForgeHand program folder (or
        # Vortex removes the deployed program files)
        self.program.unlink()
        branch = self.chosen_branch(script)
        text = "\n".join(branch)
        # the fallback branch runs the removal, then starts
        # the game with whatever launch route it returns
        self.assertIn("ForgeHandCleanup()", text)
        self.assertIn("ForgeHandStartGame", text)
        self.assertNotIn("shell.Run", text)
        start = "\n".join(self.function_body(
            script, "Sub ForgeHandStartGame"))
        self.assertIn("ShellExecute", start)
        cleanup = "\n".join(self.function_body(
            script, "Function ForgeHandCleanup"))
        # the recorded route wins, and the plain Ubisoft
        # route is the default when there is no record
        self.assertIn(firstrun.GAME_LAUNCH_URL, cleanup)
        self.assertIn('"launch_url"', cleanup)
        # the record it works from sits in the data folder,
        # not next to the program, so it survives the program
        # folder being deleted
        self.assertIn(str(self.game / "ForgeHandData" / "cleanup.json"),
                      cleanup)

    def test_cleanup_first_absence_restores_and_marks(self):
        script = self.build_script()
        cleanup = self.function_body(
            script, "Function ForgeHandCleanup")
        run = self.function_body(script, "Sub CleanupRun")
        text = "\n".join(run)

        def at(lines, needle):
            return next(i for i, line in enumerate(lines)
                        if needle in line)

        # the removal runs under a lock, so two launches
        # cannot run it at once
        self.assertLess(at(cleanup, "CleanupTakeLock"),
                        at(cleanup, "CleanupRun text, dataDir"))
        self.assertIn("cleanup.lock", "\n".join(cleanup))
        lock = "\n".join(self.function_body(
            script, "Function CleanupTakeLock"))
        self.assertIn("DateDiff", lock)
        # stage one: the forges are restored, the absence is
        # marked, and the run ends there; the shortcut, the
        # data folder and the script itself are only touched
        # on a later launch where the mark is already there
        self.assertLess(at(run, "CleanupRestoreForge(backup"),
                        at(run, "CreateTextFile(markPath"))
        self.assertLess(at(run, "If Not fso.FileExists(markPath)"),
                        at(run, "CleanupRestoreShortcut(text)"))
        self.assertLess(at(run, "CleanupRestoreShortcut(text)"),
                        at(run, "CleanupDeleteState(dataDir, "
                           "skippedBackups)"))
        self.assertLess(at(run, "CleanupDeleteState(dataDir, "
                           "skippedBackups)"),
                        at(run, "DeleteFile WScript.ScriptFullName"))
        # a failed restore stops the removal before the mark
        # and before anything is deleted
        self.assertLess(at(run, "If failed Then"),
                        at(run, "CreateTextFile(markPath"))
        self.assertLess(at(run, "If failed Then"),
                        at(run, "CleanupRestoreShortcut(text)"))

    def test_cleanup_checks_hashes_around_the_restore_copy(self):
        script = self.build_script()
        body = self.function_body(
            script, "Function CleanupRestoreForge")
        text = "\n".join(body)

        def at(needle):
            return next(i for i, line in enumerate(body)
                        if needle in line)

        # the backup is hashed before it is copied anywhere;
        # the copy goes to a temp file next to the game file
        # and is hashed there before the swap; the game file
        # is hashed again after the swap; the backup itself
        # is never deleted by the removal
        self.assertIn('tmp = gameFile & ".forgehand-new"', text)
        self.assertLess(at("CleanupHash(backup)"),
                        at("fso.CopyFile backup, tmp"))
        self.assertLess(
            at("fso.CopyFile backup, tmp"),
            at("If CleanupHash(tmp) <> LCase(expected)"))
        self.assertLess(
            at("If CleanupHash(tmp) <> LCase(expected)"),
            at("fso.DeleteFile gameFile"))
        move = at("fso.MoveFile tmp, gameFile")
        self.assertTrue(any("CleanupHash(gameFile)" in line
                            for line in body[move:]))
        self.assertNotIn("DeleteFile backup", text)
        # a game file that matches neither the vanilla hash
        # nor the recorded build is left alone (return code
        # 2), never overwritten
        self.assertIn("current <> LCase(applied)", text)
        self.assertIn("CleanupRestoreForge = 2", text)
        # every operation in the function runs under its own
        # error handling, with Err checked after the copies
        self.assertIn("On Error Resume Next", text)
        self.assertIn("If Err.Number <> 0 Then Exit Function",
                      text)
        # hashing runs certutil directly, never through a
        # command shell that would parse the file paths
        hashing = "\n".join(self.function_body(
            script, "Function CleanupHash"))
        self.assertIn("certutil -hashfile", hashing)
        self.assertIn("shell.Exec", hashing)
        self.assertNotIn("cmd /c", script)

    def test_cleanup_forge_already_vanilla_needs_no_backup(self):
        """Stage 2 has to be resumable: a removal interrupted
        after the backups were deleted, with the game file
        already restored, must still finish on a later launch.
        CleanupRestoreForge therefore checks the game file
        against the vanilla hash before it looks at the backup
        at all, and each failure path names its check in
        cleanupFailReason, which the removal note quotes."""
        script = self.build_script()
        body_lines = self.function_body(
            script, "Function CleanupRestoreForge")
        body = "\n".join(body_lines)

        def at(needle):
            return next(i for i, line in enumerate(body_lines)
                        if needle in line)

        self.assertLess(at("If current = LCase(expected)"),
                        at("If Not fso.FileExists(backup)"))
        self.assertIn('cleanupFailReason = "the backup for a '
                      'game file is missing"', body)
        self.assertIn('cleanupFailReason = "a backup did not '
                      'match its recorded hash"', body)
        self.assertIn('cleanupFailReason = "a game file could '
                      'not be checked"', body)
        run = "\n".join(self.function_body(
            script, "Sub CleanupRun"))
        self.assertIn("& cleanupFailReason &", run)
        self.assertIn('cleanupFailReason = "the removal '
                      'record is missing a backup entry"', run)

    def test_cleanup_note_only_claims_what_happened(self):
        """The removal note is assembled from what the stage
        actually did: the shortcut sentence follows the
        outcome code from CleanupRestoreShortcut, so a
        shortcut that was skipped or left alone is never
        described as put back, and the old unconditional
        claim is gone from the script."""
        script = self.build_script()
        run = "\n".join(self.function_body(
            script, "Sub CleanupRun"))
        self.assertIn("shortcutRc = CleanupRestoreShortcut(text)",
                      run)
        self.assertIn("If shortcutRc = 1 Then", run)
        self.assertIn("ElseIf shortcutRc = 2 Then", run)
        self.assertIn("The game shortcut was put back the way "
                      "it was.", run)
        self.assertIn("There was no game shortcut to put back.",
                      run)
        self.assertIn("is not the one ForgeHand set up, so it "
                      "was left as it is.", run)
        self.assertIn("& forgeNote &", run)
        self.assertIn("& shortcutNote &", run)
        self.assertNotIn(
            "Your original forges and the game shortcut were "
            "put back, and ForgeHand's own files were deleted.",
            script)

    def test_cleanup_restores_the_shortcut_from_the_kept_copy(self):
        script = self.build_script()
        body_lines = self.function_body(
            script, "Function CleanupRestoreShortcut")
        body = "\n".join(body_lines)
        # the function defaults to failure (0) and reports an
        # outcome code: 1 restored, 2 nothing to put back,
        # 3 the file at the recorded place is not ForgeHand's
        # wired shortcut and was left alone
        self.assertEqual(body_lines[1].strip(),
                         "CleanupRestoreShortcut = 0")
        self.assertIn("CleanupRestoreShortcut = 1", body)
        self.assertIn("CleanupRestoreShortcut = 2", body)
        self.assertIn("CleanupRestoreShortcut = 3", body)
        # the shortcut goes back by copying the byte for byte
        # copy setup kept, under its original file name, and
        # the restored file is verified by hash against the
        # copy, not just by size
        self.assertIn('"shortcut_copy"', body)
        self.assertIn('"shortcut_original_file"', body)
        self.assertIn("fso.CopyFile copyPath, target", body)
        self.assertIn("CleanupHash(copyPath)", body)
        self.assertIn("CleanupHash(target)", body)
        self.assertNotIn("GetFile(target).Size", body)

        def at(needle):
            return next(i for i, line in enumerate(body_lines)
                        if needle in line)

        # the file at the recorded place is only replaced
        # after it has been shown to be the wired shortcut:
        # the wired check runs before the copy is validated
        # and before anything is copied or deleted, and a
        # file that is not the wired shortcut ends the
        # function with the left alone code
        self.assertLess(at("CleanupIsWiredShortcut(target)"),
                        at("If Len(copyPath) = 0"))
        self.assertLess(at("CleanupIsWiredShortcut(target)"),
                        at("fso.CopyFile copyPath, target"))
        self.assertIn("If Not fso.FileExists(copyPath) "
                      "Then Exit Function", body)
        # a missing recorded shortcut sends the search over
        # the desktop for a wired shortcut under another
        # name, so a renamed one is not left behind dead
        self.assertIn("CleanupFindWiredShortcut(desktop)", body)
        wired = "\n".join(self.function_body(
            script, "Function CleanupIsWiredShortcut"))
        # wired means: a .lnk whose target is wscript.exe
        # and whose arguments name this launcher
        self.assertIn("CreateShortcut", wired)
        self.assertIn('"wscript.exe"', wired)
        self.assertIn("link.Arguments", wired)
        self.assertIn("WScript.ScriptFullName", wired)

    def test_cleanup_keeps_the_users_mod_payloads(self):
        script = self.build_script()
        body = "\n".join(self.function_body(
            script, "Function CleanupDeleteState"))
        # ForgeHand's own state is deleted, but the Mods
        # folder, which holds the user's downloaded payload
        # files, is explicitly left out of the sweep
        self.assertIn('"Mods"', body)
        self.assertIn("vbTextCompare", body)
        run = self.function_body(script, "Sub CleanupRun")
        text = "\n".join(run)

        def at(needle):
            return next(i for i, line in enumerate(run)
                        if needle in line)

        # and the script only deletes itself after the state
        # deletion has reported success
        self.assertLess(at("If Not CleanupDeleteState(dataDir, "
                           "skippedBackups)"),
                        at("DeleteFile WScript.ScriptFullName"))

    def test_cleanup_missing_game_file_is_restored_from_the_backup(self):
        """A game file that is missing altogether at removal
        time: the restore may only report success once the
        file is back. A leftover temp holding the right hash
        is moved in; anything else (no temp, or a temp with
        the wrong hash) falls through to copying the hash
        verified backup through the same temp, verify, move
        sequence as a present file, and a failed copy reports
        failure. The earlier shape of this branch reported
        success with nothing restored whenever the temp was
        missing or wrong, and the removal then went on to
        delete the backup: the game was left with no forge
        file and no way back."""
        script = self.build_script()
        body = self.function_body(
            script, "Function CleanupRestoreForge")
        start = next(i for i, line in enumerate(body)
                     if "If Not fso.FileExists(gameFile) Then"
                     in line)
        # the branch ends at its own Exit Function, the one
        # at the function's indent level just before the
        # closing End If (the branch has earlier exits of its
        # own, deeper in)
        end = next(i for i, line in enumerate(body)
                   if i > start
                   and line == "        Exit Function")
        block = body[start:end + 1]
        self.assertEqual(body[end + 1].strip(), "End If")
        text = "\n".join(block)

        def at(needle):
            return next(i for i, line in enumerate(block)
                        if needle in line)

        # the verified leftover temp is still used first
        self.assertLess(at("If fso.FileExists(tmp)"),
                        at("fso.CopyFile backup, tmp"))
        # then the backup is copied to the temp, the temp is
        # hashed, and only a verified copy is moved in and
        # hashed again in its place
        copy_at = at("fso.CopyFile backup, tmp")
        self.assertLess(
            copy_at,
            at("If CleanupHash(tmp) <> LCase(expected)"))
        move = next(i for i, line in enumerate(block)
                    if i > copy_at
                    and "fso.MoveFile tmp, gameFile" in line)
        self.assertTrue(any("CleanupHash(gameFile)" in line
                            for line in block[move:]))
        # success is reported exactly twice in the branch:
        # once for the verified leftover temp, once for the
        # verified backup copy. The old branch also reported
        # it for a wrong temp and for no temp at all.
        self.assertEqual(text.count("CleanupRestoreForge = 1"),
                         2)

    def test_cleanup_keeps_the_backup_of_a_skipped_forge(self):
        """Stage two deletes ForgeHand's own files, but the
        vanilla backup of a forge it skipped (the game file
        matched neither recorded hash) is the only recorded
        copy of the original: deleting it would strand the
        skipped file with no way back. CleanupRun therefore
        collects the backup path of every skipped forge and
        hands the list to the state deletion, which leaves
        those files, and the folder holding them, in place;
        the removal note says the backup was kept and why."""
        script = self.build_script()
        run = "\n".join(self.function_body(
            script, "Sub CleanupRun"))
        self.assertIn("skippedBackups = skippedBackups & "
                      "backup & vbLf", run)
        self.assertIn("CleanupDeleteState(dataDir, "
                      "skippedBackups)", run)
        self.assertIn("the recorded vanilla backup of each "
                      "was kept in the ForgeHandData folder",
                      run)
        self.assertIn("because it is the only recorded copy "
                      "of the original file", run)
        self.assertIn("& stateNote &", run)
        self.assertIn("apart from the backups that were kept",
                      run)
        body = "\n".join(self.function_body(
            script, "Function CleanupDeleteState"))
        self.assertIn("Function CleanupDeleteState(dataDir, "
                      "keepPaths)", body)
        # kept files are left out of the sweeps, and a folder
        # holding one loses only its other files
        self.assertIn("If Not CleanupPathIsKept(file.Path, "
                      "keepPaths) Then", body)
        self.assertIn("CleanupHasKeptFile(subFolder.Path, "
                      "keepPaths)", body)
        kept = "\n".join(self.function_body(
            script, "Function CleanupPathIsKept"))
        self.assertIn("vbLf & path & vbLf", kept)

    def test_cleanup_uses_the_current_desktop(self):
        """The cleanup record freezes the desktop folder as
        it was at setup. If the desktop moves afterwards
        (OneDrive folder backup toggled, a profile change),
        the recorded folder is wrong and the shortcut restore
        would look where the shortcut is not, leaving a dead
        wired shortcut behind. The generated script asks the
        shell for the desktop as it is at removal time and
        uses that for the restore and for the hunt for a
        renamed wired shortcut; the recorded folder is only
        the fallback when the shell cannot answer."""
        script = self.build_script()
        body = "\n".join(self.function_body(
            script, "Function CleanupCurrentDesktop"))
        self.assertIn('CreateObject("Shell.Application")',
                      body)
        self.assertIn('NameSpace("shell:Desktop")', body)
        self.assertIn("folder.Self.Path", body)
        restore = self.function_body(
            script, "Function CleanupRestoreShortcut")

        def at(needle):
            return next(i for i, line in enumerate(restore)
                        if needle in line)

        self.assertLess(at("CleanupCurrentDesktop()"),
                        at('CleanupValue(text, "desktop"'))
        self.assertIn("CleanupFindWiredShortcut(desktop)",
                      "\n".join(restore))

    def test_cleanup_hash_follows_the_pinned_parsing_rule(self):
        """The certutil parsing rule is pinned twice: against
        the Python port (CertutilOutputTests) and here,
        against the CleanupHash body in the generated script
        itself, so a change to the script's rule fails even
        if the port is left alone. The rule: carriage returns
        removed, the output split into lines, spaces stripped
        from each line, the first line that is exactly 64 hex
        characters wins, lowercased, and the search stops
        there."""
        body = self.function_body(
            self.build_script(), "Function CleanupHash")
        lines = [line.strip() for line in body]
        self.assertEqual(lines[1], 'CleanupHash = ""')
        text = "\n".join(body)
        self.assertIn('Replace(out, vbCr, "")', text)
        self.assertIn("Split(out, vbLf)", text)

        def at(needle):
            return next(i for i, line in enumerate(lines)
                        if needle in line)

        self.assertLess(at('line = Replace(lines(i), " ", "")'),
                        at("If Len(line) = 64 Then"))
        self.assertLess(at("If Len(line) = 64 Then"),
                        at("If CleanupIsHex(line) Then"))
        self.assertLess(at("If CleanupIsHex(line) Then"),
                        at("CleanupHash = LCase(line)"))
        # the first matching line wins: the assignment is
        # followed at once by the exit
        assign = at("CleanupHash = LCase(line)")
        self.assertEqual(lines[assign + 1], "Exit Function")

    def test_launcher_write_goes_through_a_temp_file(self):
        # The launcher is written through a temp file in the
        # game folder and a replace, like the config and the
        # cleanup record: a setup stopped halfway leaves the
        # old launcher or the whole new one, never a half
        # written script a launch could trip over.
        game = self.tmp / "atomic-game"
        game.mkdir()
        seen = {}
        real_replace = os.replace

        def spy(src, dst):
            seen["src"] = Path(src)
            seen["dst"] = Path(dst)
            return real_replace(src, dst)

        with mock.patch.object(os, "replace", spy):
            path = firstrun._write_launcher(
                game, self.tmp / "program")
        self.assertEqual(seen["dst"], path)
        self.assertEqual(seen["src"].parent, game)
        self.assertNotEqual(seen["src"], path)
        self.assertFalse(seen["src"].exists())
        self.assertTrue(path.exists())

    def test_launcher_write_replaces_a_readonly_launcher(self):
        # Replacing a read-only file fails on Windows until
        # the flag is cleared, so the write clears it on the
        # old launcher first; played here with Windows
        # replace semantics.
        game = self.tmp / "readonly-game"
        game.mkdir()
        path = firstrun._write_launcher(game, self.tmp / "program")
        path.chmod(stat.S_IREAD)
        try:
            with mock.patch.object(os, "replace",
                                   _windows_replace):
                again = firstrun._write_launcher(
                    game, self.tmp / "program")
        finally:
            path.chmod(stat.S_IREAD | stat.S_IWRITE)
        self.assertEqual(again, path)
        expected = firstrun.build_launcher_script(
            game, self.tmp / "program").encode("utf-16")
        self.assertEqual(path.read_bytes(), expected)

    def test_launcher_file_is_utf16_with_a_bom(self):
        # a game folder name with characters outside the
        # system code page: the script host only reads them
        # correctly from a UTF-16 file with a byte order mark
        game = self.tmp / "παιχνίδι syndicate"
        game.mkdir()
        path = firstrun._write_launcher(game, self.tmp / "program")
        raw = path.read_bytes()
        self.assertTrue(raw.startswith(b"\xff\xfe"))
        text = raw.decode("utf-16")
        self.assertIn(firstrun.LAUNCHER_MARKER, text)
        self.assertIn(str(game), text)
        self.assertTrue(firstrun._has_launcher_marker(path))
        # The whole file, byte for byte: the script text
        # carries \r\n endings, and a text mode write on
        # Windows would double each carriage return.
        expected = firstrun.build_launcher_script(
            game, self.tmp / "program").encode("utf-16")
        self.assertEqual(raw, expected)
        self.assertNotIn("\r\r", text)


class SetupCase(unittest.TestCase):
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

    def test_setup_and_unsetup_on_a_public_shortcut(self):
        game = self.make_game()
        link = self.plant_public_link()
        result = self.setup(game)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.shortcut_path, link)
        props = self.fake.props[str(link)]
        self.assertTrue(props["target"].endswith("wscript.exe"))
        # the cleanup record names the folder the shortcut
        # actually sits in, so the removal looks there
        from forgehand.handler import read_cleanup_record
        cleanup = read_cleanup_record(game / "ForgeHandData")
        self.assertEqual(cleanup["desktop"], str(self.public))
        result = firstrun.remove_setup(base_dir=self.base,
                                       desktop=self.desktop)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(self.fake.props[str(link)],
                         ORIGINAL_PROPS)


class SetupTests(SetupCase):
    def test_setup_records_config_and_repoints_the_game_shortcut(self):
        game = self.make_game()
        link = self.plant_game_link()
        before = sorted(p.name for p in self.desktop.iterdir())
        result = self.setup(game)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.shortcut_path, link)
        config = firstrun.read_config(self.base)
        self.assertEqual(config["version"], 2)
        self.assertEqual(config["game_dir"], str(game))
        self.assertEqual(config["forge"], FORGE_REL)
        self.assertIsNone(config["data_dir"])
        self.assertEqual(config["launcher"],
                         str(self.launcher_for(game)))
        record = config["shortcut"]
        self.assertEqual(record["kind"], "lnk")
        self.assertEqual(record["file"], GAME_LINK_NAME)
        self.assertEqual(record["original"]["target"],
                         ORIGINAL_PROPS["target"])
        # the cleanup record sits in the data folder inside
        # the game folder, not next to the program, and the
        # byte for byte copy of the game's shortcut is kept
        # with it for the launcher's removal path
        from forgehand.handler import read_cleanup_record
        data = game / "ForgeHandData"
        cleanup = read_cleanup_record(data)
        self.assertIsNotNone(cleanup)
        self.assertEqual(cleanup["game_dir"], str(game))
        self.assertEqual(cleanup["data_dir"], str(data))
        self.assertEqual(cleanup["desktop"], str(self.desktop))
        self.assertEqual(cleanup["shortcut_kind"], "lnk")
        self.assertEqual(cleanup["shortcut_file"], GAME_LINK_NAME)
        self.assertEqual(cleanup["shortcut_original_file"],
                         GAME_LINK_NAME)
        self.assertEqual(cleanup["launch_url"],
                         firstrun.GAME_LAUNCH_URL)
        self.assertEqual(cleanup["forges"], [])
        copy_path = Path(cleanup["shortcut_copy"])
        self.assertEqual(copy_path.parent, data)
        self.assertEqual(copy_path.read_bytes(),
                         link.read_bytes())
        self.assertEqual(config["shortcut_copy"],
                         str(copy_path))
        # the launcher is in the game folder and carries the
        # fallback, so deleting the program cannot dead-end it
        launcher = self.launcher_for(game)
        self.assertTrue(launcher.exists())
        # read as bytes and decode: a text mode read would
        # translate the file's \r\n endings and could mask
        # doubled carriage returns in what setup wrote
        text = launcher.read_bytes().decode("utf-16")
        self.assertIn(firstrun.LAUNCHER_MARKER, text)
        self.assertIn(firstrun.GAME_LAUNCH_URL, text)
        # the game shortcut now runs the launcher through
        # wscript, with its own icon and description untouched
        props = self.fake.props[str(link)]
        self.assertTrue(props["target"].endswith("wscript.exe"))
        self.assertIn(str(launcher), props["arguments"])
        self.assertEqual(props["working_dir"], str(game))
        self.assertEqual(props["icon_location"],
                         ORIGINAL_PROPS["icon_location"])
        self.assertEqual(props["description"],
                         ORIGINAL_PROPS["description"])
        # nothing was added to the desktop
        after = sorted(p.name for p in self.desktop.iterdir())
        self.assertEqual(before, after)

    def test_setup_replaces_an_internet_shortcut(self):
        game = self.make_game()
        url_text = ("[InternetShortcut]\r\n"
                    "URL=uplay://launch/1875/0\r\n"
                    "IconFile=C:\\Icons\\acs.ico\r\n"
                    "IconIndex=0\r\n")
        url_path = self.desktop / GAME_URL_NAME
        # The fixture goes on disk as bytes, never through
        # write_text: text mode on Windows translates each
        # \n to \r\n on write, which would put \r\r\n in
        # the file before ForgeHand ever reads it. A real
        # internet shortcut on a user's desktop is a file
        # with \r\n endings, and that is what this fixture
        # must be.
        url_path.write_bytes(url_text.encode("utf-8"))
        self.assertEqual(url_path.read_bytes(),
                         url_text.encode("utf-8"))
        result = self.setup(game)
        self.assertTrue(result.ok, result.message)
        self.assertFalse(url_path.exists())
        self.assertTrue(self.game_link.exists())
        props = self.fake.props[str(self.game_link)]
        self.assertTrue(props["target"].endswith("wscript.exe"))
        self.assertEqual(props["icon_location"],
                         r"C:\Icons\acs.ico,0")
        config = firstrun.read_config(self.base)
        record = config["shortcut"]
        self.assertEqual(record["kind"], "url")
        self.assertEqual(record["original_file"], GAME_URL_NAME)
        self.assertEqual(record["original_text"], url_text)
        self.assertNotIn("\r\r", record["original_text"])
        # the cleanup record names the internet shortcut as
        # the file to put back, keeps a byte for byte copy of
        # it, and records its address as the launch route
        from forgehand.handler import read_cleanup_record
        cleanup = read_cleanup_record(game / "ForgeHandData")
        self.assertEqual(cleanup["shortcut_kind"], "url")
        self.assertEqual(cleanup["shortcut_file"], GAME_LINK_NAME)
        self.assertEqual(cleanup["shortcut_original_file"],
                         GAME_URL_NAME)
        self.assertEqual(cleanup["launch_url"],
                         "uplay://launch/1875/0")
        self.assertEqual(
            Path(cleanup["shortcut_copy"]).read_bytes(),
            url_text.encode("utf-8"))
        # unsetup puts the internet shortcut back byte for byte
        result = firstrun.remove_setup(base_dir=self.base,
                                       desktop=self.desktop)
        self.assertTrue(result.ok, result.message)
        self.assertFalse(self.game_link.exists())
        self.assertTrue(url_path.exists())
        self.assertEqual(url_path.read_bytes(),
                         url_text.encode("utf-8"))

    def test_shell_notify_names_the_swapped_shortcut_files(self):
        # Wiring an internet shortcut swaps the desktop file
        # (the .url goes away, a .lnk takes its place), and
        # the restore swaps them back. Both swaps name the two
        # files to the shell, so Explorer drops the removed
        # file's icon instead of drawing it next to the new
        # one and showing two icons for the game.
        game = self.make_game()
        url_path = self.desktop / GAME_URL_NAME
        url_path.write_bytes(
            b"[InternetShortcut]\r\n"
            b"URL=uplay://launch/1875/0\r\n")
        calls = []

        def record(removed=None, added=None):
            calls.append((removed, added))
            return "sent"

        with mock.patch.object(firstrun,
                               "_notify_shell_of_change",
                               record):
            result = self.setup(game)
            self.assertTrue(result.ok, result.message)
            # the setup record keeps the notice's status, so
            # a real run can be checked afterwards for whether
            # the shell was really told about the swap
            config = firstrun.read_config(self.base)
            self.assertEqual(
                config["shortcut"]["shell_notice"], "sent")
            result = firstrun.remove_setup(
                base_dir=self.base, desktop=self.desktop)
            self.assertTrue(result.ok, result.message)
        self.assertEqual(
            calls,
            [(url_path, self.game_link),
             (self.game_link, url_path)])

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

    def test_unsetup_restores_an_ansi_url_shortcut_byte_for_byte(self):
        # An internet shortcut stored in the system ANSI code
        # page: the accented letter in the icon path is the
        # single byte 0xE9, which is not valid UTF-8. Reading
        # the file replaces that byte in the recorded text,
        # so a restore rebuilt from the text would put back a
        # damaged file. The restore has to come from the byte
        # for byte copy setup kept in the data folder, and the
        # file must come back exactly as it was.
        game = self.make_game()
        url_bytes = (b"[InternetShortcut]\r\n"
                     b"URL=uplay://launch/1875/0\r\n"
                     b"IconFile=C:\\Icons\\caf\xe9.ico\r\n"
                     b"IconIndex=0\r\n")
        url_path = self.desktop / GAME_URL_NAME
        url_path.write_bytes(url_bytes)
        result = self.setup(game)
        self.assertTrue(result.ok, result.message)
        self.assertFalse(url_path.exists())
        # the recorded text really is damaged by the decode,
        # which is what makes this test prove the restore
        # used the kept copy rather than the text
        config = firstrun.read_config(self.base)
        self.assertNotEqual(
            config["shortcut"]["original_text"].encode("utf-8"),
            url_bytes)
        result = firstrun.remove_setup(base_dir=self.base,
                                       desktop=self.desktop)
        self.assertTrue(result.ok, result.message)
        self.assertTrue(url_path.exists())
        self.assertEqual(url_path.read_bytes(), url_bytes)

    def test_setup_and_unsetup_with_a_readonly_url_shortcut(self):
        # A read-only file cannot be unlinked or replaced on
        # Windows until its read-only flag is cleared, so one
        # read-only internet shortcut would abort setup (and
        # unsetup) halfway through. Setup and unsetup clear
        # the flag on the files they own first; the round
        # trip below is the flow that must survive it.
        import stat
        game = self.make_game()
        url_bytes = (b"[InternetShortcut]\r\n"
                     b"URL=uplay://launch/1875/0\r\n")
        url_path = self.desktop / GAME_URL_NAME
        url_path.write_bytes(url_bytes)
        url_path.chmod(stat.S_IREAD)
        try:
            result = self.setup(game)
            self.assertTrue(result.ok, result.message)
            self.assertFalse(url_path.exists())
            result = firstrun.remove_setup(
                base_dir=self.base, desktop=self.desktop)
            self.assertTrue(result.ok, result.message)
            self.assertEqual(url_path.read_bytes(), url_bytes)
        finally:
            if url_path.exists():
                url_path.chmod(stat.S_IREAD | stat.S_IWRITE)

    def test_setup_without_a_game_shortcut(self):
        game = self.make_game()
        result = self.setup(game)
        self.assertTrue(result.ok, result.message)
        self.assertIn("no desktop shortcut", result.message)
        self.assertIsNone(result.shortcut_path)
        config = firstrun.read_config(self.base)
        self.assertIsNone(config["shortcut"])
        self.assertTrue(self.launcher_for(game).exists())
        self.assertEqual(self.fake.updates, [])

    def test_setup_twice_with_same_settings_is_fine(self):
        game = self.make_game()
        self.plant_game_link()
        self.assertTrue(self.setup(game).ok)
        again = self.setup(game)
        self.assertTrue(again.ok, again.message)
        self.assertIn("already set up", again.message)
        self.assertNotIn("pointed at ForgeHand again",
                         again.message)
        # if the launcher goes missing, setup puts it back
        self.launcher_for(game).unlink()
        third = self.setup(game)
        self.assertTrue(third.ok, third.message)
        self.assertIn("rewritten", third.message)
        self.assertTrue(self.launcher_for(game).exists())

    def test_setup_rewires_the_shortcut_after_a_completed_removal(self):
        # The reinstall after only the program file was
        # deleted and later put back: in between, the
        # launcher's removal ran to completion, so the
        # original shortcut is back on the desktop, the
        # launcher file and the data folder state are gone,
        # and only the config next to the program survived.
        # Running setup again must notice the shortcut is no
        # longer wired and point it at ForgeHand again;
        # reporting "already set up" while nothing on the
        # desktop runs the launcher would strand the install.
        game = self.make_game()
        link = self.plant_game_link()
        self.assertTrue(self.setup(game).ok)
        # the completed removal, as the launcher leaves
        # things: original shortcut back, its own files gone
        self.fake.plant(link, **ORIGINAL_PROPS)
        self.launcher_for(game).unlink()
        shutil.rmtree(game / "ForgeHandData")
        result = self.setup(game)
        self.assertTrue(result.ok, result.message)
        self.assertIn("pointed at ForgeHand again",
                      result.message)
        props = self.fake.props[str(link)]
        self.assertTrue(props["target"].endswith("wscript.exe"))
        self.assertIn(str(self.launcher_for(game)),
                      props["arguments"])
        self.assertTrue(self.launcher_for(game).exists())
        # the kept copy of the original is back in the data
        # folder, and the record still names the true
        # original, not ForgeHand's own wiring
        from forgehand.handler import read_cleanup_record
        cleanup = read_cleanup_record(game / "ForgeHandData")
        self.assertEqual(
            Path(cleanup["shortcut_copy"]).read_bytes(),
            link.read_bytes())
        config = firstrun.read_config(self.base)
        self.assertEqual(
            config["shortcut"]["original"]["target"],
            ORIGINAL_PROPS["target"])

    def test_setup_rewires_an_internet_shortcut_after_a_removal(self):
        # The same reinstall, for a game whose shortcut was
        # an internet shortcut: the removal put the .url back
        # and took the wired .lnk away, so setup has to wire
        # it up again from the .url, keeping its text as the
        # recorded original.
        game = self.make_game()
        url_text = ("[InternetShortcut]\r\n"
                    "URL=uplay://launch/1875/0\r\n"
                    "IconFile=C:\\Icons\\acs.ico\r\n"
                    "IconIndex=0\r\n")
        url_path = self.desktop / GAME_URL_NAME
        url_path.write_bytes(url_text.encode("utf-8"))
        self.assertTrue(self.setup(game).ok)
        self.game_link.unlink()
        self.fake.props.pop(str(self.game_link), None)
        url_path.write_bytes(url_text.encode("utf-8"))
        self.launcher_for(game).unlink()
        shutil.rmtree(game / "ForgeHandData")
        result = self.setup(game)
        self.assertTrue(result.ok, result.message)
        self.assertIn("pointed at ForgeHand again",
                      result.message)
        self.assertFalse(url_path.exists())
        self.assertTrue(self.game_link.exists())
        props = self.fake.props[str(self.game_link)]
        self.assertTrue(props["target"].endswith("wscript.exe"))
        config = firstrun.read_config(self.base)
        self.assertEqual(config["shortcut"]["original_text"],
                         url_text)

    def test_setup_explains_a_permission_failure(self):
        # A write Windows refuses (the program put in a
        # protected folder, or a protected game folder)
        # reaches the user as plain words naming the likely
        # cause, not as the raw system error.
        game = self.make_game()
        self.plant_game_link()
        with mock.patch.object(
                firstrun, "_write_launcher",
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
        link = self.plant_game_link()
        self.assertTrue(self.setup(game_a).ok)
        updates_before = len(self.fake.updates)
        result = self.setup(game_b)
        self.assertFalse(result.ok)
        self.assertIn("already set up for a different game folder",
                      result.message)
        self.assertIn("unsetup", result.message)
        config = firstrun.read_config(self.base)
        self.assertEqual(config["game_dir"], str(game_a))
        self.assertEqual(len(self.fake.updates), updates_before)
        self.assertFalse(self.launcher_for(game_b).exists())
        self.assertEqual(self.fake.props[str(link)]["working_dir"],
                         str(game_a))

    def test_setup_refuses_a_foreign_launcher_file(self):
        game = self.make_game()
        foreign = self.launcher_for(game)
        foreign.write_bytes(
            "someone else's script".encode("utf-8"))
        link = self.plant_game_link()
        result = self.setup(game)
        self.assertFalse(result.ok)
        self.assertIn("did not write it", result.message)
        self.assertEqual(foreign.read_bytes(),
                         "someone else's script".encode("utf-8"))
        self.assertIsNone(firstrun.read_config(self.base))
        self.assertEqual(self.fake.updates, [])
        self.assertEqual(self.fake.props[str(link)],
                         ORIGINAL_PROPS)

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
        self.assertEqual(config["version"], 2)
        self.assertEqual(config["shortcut"]["kind"], "lnk")
        props = self.fake.props[str(link)]
        self.assertTrue(props["target"].endswith("wscript.exe"))

    def test_setup_reuses_the_recorded_original(self):
        # A removal that stopped halfway leaves the config
        # gone with the program folder, the desktop shortcut
        # still pointing at the launcher, and the true
        # original in the cleanup record. Reinstalling and
        # running setup must recover that original, not
        # record ForgeHand's own wiring as the original.
        game = self.make_game()
        link = self.plant_game_link()
        self.assertTrue(self.setup(game).ok)
        from forgehand.handler import read_cleanup_record
        record = read_cleanup_record(game / "ForgeHandData")
        copy_path = Path(record["shortcut_copy"])
        copy_bytes = copy_path.read_bytes()
        # the kept copy is a shortcut file in its own right:
        # plant its properties so setup can read the
        # original back from it, as it would on Windows
        self.fake.plant(copy_path, **ORIGINAL_PROPS)
        firstrun.config_path(self.base).unlink()
        result = self.setup(game)
        self.assertTrue(result.ok, result.message)
        # the kept copy was not overwritten with the wired
        # shortcut, and the new record names the true original
        self.assertEqual(copy_path.read_bytes(), copy_bytes)
        config = firstrun.read_config(self.base)
        self.assertEqual(config["shortcut"]["kind"], "lnk")
        self.assertEqual(config["shortcut"]["original"]["target"],
                         ORIGINAL_PROPS["target"])
        self.assertEqual(config["shortcut_copy"], str(copy_path))
        # the shortcut itself is still wired, as it was
        self.assertTrue(
            self.fake.props[str(link)]["target"]
            .endswith("wscript.exe"))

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
        self.assertFalse(self.launcher_for(game).exists())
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

    def test_unsetup_restores_the_shortcut_and_removes_the_wiring(self):
        game = self.make_game()
        link = self.plant_game_link()
        self.assertTrue(self.setup(game).ok)
        self.assertNotEqual(self.fake.props[str(link)],
                            ORIGINAL_PROPS)
        strays = [self.desktop / "keep.txt",
                  self.base / "keep.txt",
                  game / "keep.txt"]
        for stray in strays:
            stray.write_text("keep me", encoding="utf-8")
        result = self.unsetup()
        self.assertTrue(result.ok, result.message)
        self.assertEqual(self.fake.props[str(link)],
                         ORIGINAL_PROPS)
        self.assertFalse(self.launcher_for(game).exists())
        self.assertIsNone(firstrun.read_config(self.base))
        for stray in strays:
            self.assertEqual(stray.read_text(encoding="utf-8"),
                             "keep me")

    def test_unsetup_when_not_set_up(self):
        result = self.unsetup()
        self.assertTrue(result.ok, result.message)
        self.assertIn("not set up", result.message)

    def test_unsetup_with_damaged_config_removes_nothing(self):
        game = self.make_game()
        link = self.plant_game_link()
        self.assertTrue(self.setup(game).ok)
        firstrun.config_path(self.base).write_bytes(b"damaged")
        result = self.unsetup()
        self.assertFalse(result.ok)
        self.assertTrue(firstrun.config_path(self.base).exists())
        self.assertTrue(self.launcher_for(game).exists())
        self.assertTrue(
            self.fake.props[str(link)]["target"]
            .endswith("wscript.exe"))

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
        game = self.make_game()
        self.plant_game_link()
        self.assertTrue(self.setup(game).ok)
        launcher = self.launcher_for(game)
        launcher.write_bytes(
            "the user replaced this file".encode("utf-8"))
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
        # setup's fields survived the handler's rewrite
        self.assertEqual(record["shortcut_file"], GAME_LINK_NAME)
        self.assertEqual(record["desktop"], str(self.desktop))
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
        self.assertNotIn("shortcut_file", record)
        self.plant_game_link()
        result = self.setup(self.game, data_dir=self.data)
        self.assertTrue(result.ok, result.message)
        record = self.read_record()
        self.assertEqual(len(record["forges"]), 1)
        self.assertEqual(record["shortcut_file"], GAME_LINK_NAME)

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

    def test_the_record_lives_in_the_data_folder(self):
        # the whole design in one check: the record and the
        # backups are in the data folder, so deleting the
        # program folder (the config goes with it) leaves the
        # removal path everything it needs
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
        self.assertTrue(Path(record["shortcut_copy"]).exists())
        self.assertTrue(
            (self.game / firstrun.LAUNCHER_NAME).exists())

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

    def test_the_record_matches_the_launchers_text_format(self):
        # The launcher reads cleanup.json as text with a
        # small scanner: it looks for "key": " and reads to
        # the closing quote, and it walks each forge entry's
        # fields in a fixed order. This test reimplements
        # that scan against a record the real setup and a
        # real apply produced, so a change to the writer's
        # formatting or field order fails here instead of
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

        value, _ = scan(text, "launch_url")
        self.assertEqual(value, record["launch_url"])
        value, _ = scan(text, "data_dir")
        self.assertEqual(value, record["data_dir"])
        value, _ = scan(text, "shortcut_copy")
        self.assertEqual(value, record["shortcut_copy"])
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

    def embedded_record(self):
        # The record embedded in the launcher in the game
        # folder, read back the way a reader has to: the
        # string pieces of EmbeddedCleanupRecord, with the
        # script's doubled quotes undoubled and joined, are
        # the record's JSON text.
        raw = (self.game / firstrun.LAUNCHER_NAME).read_bytes()
        script = raw.decode("utf-16")
        start = script.index("Function EmbeddedCleanupRecord")
        end = script.index("End Function", start)
        pieces = re.findall(r'text = text & "(.*)"',
                            script[start:end])
        text = "".join(p.replace('""', '"') for p in pieces)
        return json.loads(text) if text else None

    def test_record_carries_the_url_shortcuts_own_contents(self):
        # The embedded fallback can only put an internet
        # shortcut back from what the record holds, so the
        # record carries the shortcut's text and the kept
        # copy's hash next to the copy's path.
        url_text = ("[InternetShortcut]\r\n"
                    "URL=uplay://launch/1875/0\r\n")
        (self.desktop / GAME_URL_NAME).write_bytes(
            url_text.encode("utf-8"))
        result = self.setup(self.game, data_dir=self.data)
        self.assertTrue(result.ok, result.message)
        record = self.read_record()
        self.assertEqual(record["shortcut_text"], url_text)
        self.assertEqual(
            record["shortcut_sha256"],
            hashlib.sha256(
                url_text.encode("utf-8")).hexdigest())

    def test_record_carries_the_lnk_shortcuts_properties(self):
        self.plant_game_link()
        result = self.setup(self.game, data_dir=self.data)
        self.assertTrue(result.ok, result.message)
        record = self.read_record()
        self.assertEqual(record["shortcut_target"],
                         ORIGINAL_PROPS["target"])
        self.assertEqual(record["shortcut_arguments"],
                         ORIGINAL_PROPS["arguments"])
        self.assertEqual(record["shortcut_working_dir"],
                         ORIGINAL_PROPS["working_dir"])
        self.assertEqual(record["shortcut_icon"],
                         ORIGINAL_PROPS["icon_location"])
        self.assertEqual(record["shortcut_description"],
                         ORIGINAL_PROPS["description"])
        self.assertEqual(
            record["shortcut_sha256"],
            hashlib.sha256(b"stand-in shortcut").hexdigest())

    def test_setup_embeds_the_record_in_the_launcher(self):
        self.plant_game_link()
        result = self.setup(self.game, data_dir=self.data)
        self.assertTrue(result.ok, result.message)
        embedded = self.embedded_record()
        self.assertIsNotNone(embedded)
        self.assertEqual(embedded["shortcut_file"],
                         GAME_LINK_NAME)
        self.assertEqual(embedded["forges"], [])
        self.assertEqual(embedded, self.read_record())

    def test_apply_refreshes_the_launchers_embedded_record(self):
        from forgehand.handler import sha256_file
        self.plant_game_link()
        result = self.setup(self.game, data_dir=self.data)
        self.assertTrue(result.ok, result.message)
        self.apply_mods()
        embedded = self.embedded_record()
        self.assertIsNotNone(embedded)
        self.assertEqual(len(embedded["forges"]), 1)
        entry = embedded["forges"][0]
        self.assertEqual(entry["applied_sha256"],
                         sha256_file(self.forge_file))
        self.assertEqual(embedded, self.read_record())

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
        self.assertTrue(
            self.fake.props[str(link)]["target"]
            .endswith("wscript.exe"))
        rc = self.run_cli(["unsetup"])
        self.assertEqual(rc, 0)
        self.assertIsNone(firstrun.read_config(self.base))
        self.assertEqual(self.fake.props[str(link)],
                         ORIGINAL_PROPS)
        self.assertFalse(self.launcher_for(game).exists())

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
        # setup is gone: no record, no launcher, and the
        # shortcut holds its original properties again
        self.assertEqual((game / FORGE_REL).read_bytes(),
                         vanilla)
        self.assertIsNone(firstrun.read_config(self.base))
        self.assertFalse(self.launcher_for(game).exists())
        self.assertEqual(self.fake.props[str(link)],
                         ORIGINAL_PROPS)

    def test_uninstall_stops_when_a_forge_cannot_be_put_back(self):
        game = self.make_real_game()
        link = self.plant_game_link()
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
        self.assertTrue(self.launcher_for(game).exists())
        self.assertTrue(
            self.fake.props[str(link)]["target"]
            .endswith("wscript.exe"))
        self.assertEqual((game / FORGE_REL).read_bytes(),
                         b"updated game bytes")

    def test_uninstall_after_setup_only(self):
        # Nothing was ever applied: the restore has nothing
        # to do, and the undo still goes ahead.
        game = self.make_game()
        link = self.plant_game_link()
        self.assertEqual(
            self.run_cli(["--game", str(game), "setup"]), 0)
        rc, out = self.run_cli_captured(["uninstall"])
        self.assertEqual(rc, 0, out)
        self.assertIsNone(firstrun.read_config(self.base))
        self.assertFalse(self.launcher_for(game).exists())
        self.assertEqual(self.fake.props[str(link)],
                         ORIGINAL_PROPS)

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
        self.assertFalse(self.launcher_for(game).exists())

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
        self.assertIn("forgehand uninstall", out)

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
