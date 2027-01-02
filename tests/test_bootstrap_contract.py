"""Contract tests for the zero setup bootstrap records.

The 2.0.0 install has no setup run. The user puts dxgi.dll
and the forgehand folder into the game folder, and on the
first launch the dxgi.dll runs the handler sync; the handler,
finding no install record, bootstraps one from its own
location (firstrun.bootstrap_install). The records that
bootstrap writes have to satisfy the same readers the old
setup records satisfied:

- the native cleanup parser in the DLL (fh_cleanup.c), which
  requires a top level version of 2 and a forges list, and per
  forge a non empty game_file and backup, a vanilla_sha256 of
  exactly 64 hex characters, and an applied_sha256 that is
  empty or exactly 64 hex characters, with every game_file
  under the game folder and every backup under the data
  folder;
- firstrun.read_config and the uninstall path
  (firstrun.remove_setup, driven end to end by the CLI
  uninstall command);
- the DLL absence path, which after the program folder is
  deleted works only from what the data folder holds: the
  cleanup record, the journals, the backups and the log,
  under the names fh_journal_path_for and the fh_paths
  fields derive.

The field by field record checks below follow
CleanupRecordTests in test_setup.py (in particular
test_the_record_matches_the_dlls_text_format). The native
harness check follows NativeRecordContractTests in
test_native_harness.py: the harness does expose a way to
feed it a record (run_harness.sh parse FILE, the parse mode
of fh_host_harness.c), so the bootstrapped record goes
through the real C parser here, not only through the Python
replication of its rules.

Everything runs in temporary folders, in the fixture style
of test_setup.py: a fake game folder with fixture forges, a
deployed program folder inside it holding a stand-in
forgehand.exe, and a stand-in dxgi.dll carrying ForgeHand's
marker byte string, which is how the bootstrap tells
ForgeHand's DLL from a foreign one.
"""
import hashlib
import io
import json
import shutil
import subprocess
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
from forgehand import handler as handler_module
from forgehand.cli import main as cli_main
from forgehand.handler import Handler, read_cleanup_record, sha256_file

FORGE_REL = "dlc_14/DataPC_14_dlc.forge"
ROOT_FORGE_REL = "DataPC_root.forge"
PAYLOAD_NAME = "0001_-_ACVI_Test_A.data"
ROOT_PAYLOAD_NAME = "0001_-_ACVI_Root_A.data"
HEX_DIGITS = frozenset("0123456789abcdefABCDEF")

ROOT = Path(__file__).resolve().parent.parent
HARNESS_SCRIPT = ROOT / "tests" / "native" / "run_harness.sh"
COMPILER = (shutil.which("cc") or shutil.which("clang")
            or shutil.which("gcc"))
ON_WINDOWS = sys.platform == "win32"
POSIX_SKIP = "the native harness is a POSIX host build and "\
             "cannot build with a Windows target compiler"


def is_64_hex(value):
    return isinstance(value, str) and len(value) == 64 \
        and all(c in HEX_DIGITS for c in value)


def is_under(path, folder):
    """Whether path sits under folder, the containment the
    DLL's fh_load_record requires of every game_file (under
    the game folder) and every backup (under the data
    folder). Compared on resolved paths, as path parts, so a
    sibling whose name merely starts with the same letters
    does not count."""
    try:
        Path(path).resolve().relative_to(Path(folder).resolve())
    except ValueError:
        return False
    return True


def journal_name_for(game_file, game_dir):
    """The journal file name the native code derives for one
    record entry, replicating fh_journal_path_for in
    fh_cleanup.c: the forge's path relative to the game
    folder, case folded, with separators turned into two
    underscores, is the stem; the default forge (whose stem
    is dlc_14__datapc_14_dlc.forge) keeps the plain name
    journal.json, and every other forge gets
    journal-<stem>.json."""
    rel = Path(game_file).resolve().relative_to(
        Path(game_dir).resolve()).as_posix()
    stem = rel.casefold().replace("/", "__")
    if stem == "dlc_14__datapc_14_dlc.forge":
        return "journal.json"
    return "journal-" + stem + ".json"


class BootstrapContractCase(unittest.TestCase):
    """A deployed install that has not launched yet: the
    forgehand folder and a marked dxgi.dll sit in a fake
    game folder, and there is no config and no cleanup
    record anywhere."""

    def setUp(self):
        from test_forgehand import build_fixture_forge
        self.tmp = Path(tempfile.mkdtemp(
            prefix="forgehand-bootstrap-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        self.forge_file = self.game / FORGE_REL
        self.forge_file.parent.mkdir(parents=True)
        build_fixture_forge(self.forge_file)
        self.vanilla_bytes = self.forge_file.read_bytes()
        self.data = self.game / "ForgeHandData"
        self.desktop = self.tmp / "desktop"
        self.desktop.mkdir()
        # The deploy, by hand or by Vortex: the program
        # folder inside the game folder, holding a stand-in
        # forgehand.exe as the real frozen program folder
        # does, and ForgeHand's dxgi.dll next to it, carrying
        # the marker the bootstrap checks for.
        self.base = self.game / firstrun.PROGRAM_FOLDER_NAME
        self.base.mkdir()
        (self.base / "forgehand.exe").write_bytes(
            b"stand-in program")
        self.dll_bytes = (b"stand-in dxgi dll bytes "
                          + firstrun.DLL_MARKER)
        (self.game / firstrun.DLL_NAME).write_bytes(
            self.dll_bytes)

    # ---------- driving the install the way the DLL does ----------

    def run_cli(self, argv):
        out = io.StringIO()
        with mock.patch.object(firstrun, "program_dir",
                               lambda: self.base), \
                mock.patch.object(firstrun, "desktop_dir",
                                  lambda: self.desktop), \
                redirect_stdout(out):
            rc = cli_main(argv)
        return rc, out.getvalue()

    def plant_payload_in_mods(self):
        from test_forgehand import mod_payload
        mods = self.data / "Mods"
        mods.mkdir(parents=True, exist_ok=True)
        payload = mods / PAYLOAD_NAME
        payload.write_bytes(mod_payload({111: b"CHANGED" * 20}))
        return payload

    def run_dll_sync(self):
        """The first launch, as the DLL runs it: forgehand
        --game GAME sync (fh_run_trigger in fh_cleanup.c).
        This is the run that has to bootstrap the install
        before the sync itself can work."""
        rc, out = self.run_cli(["--game", str(self.game), "sync"])
        self.assertEqual(rc, 0, out)
        return out

    def bootstrap_and_apply(self):
        """Deploy, put a payload in the Mods folder, and run
        the DLL's sync once. Returns the cleanup record the
        bootstrap plus the apply left in the data folder."""
        self.assertIsNone(firstrun.read_config(self.base))
        self.assertIsNone(read_cleanup_record(self.data))
        self.plant_payload_in_mods()
        self.run_dll_sync()
        self.assertNotEqual(self.forge_file.read_bytes(),
                            self.vanilla_bytes)
        record = read_cleanup_record(self.data)
        self.assertIsNotNone(record)
        return record


class BootstrapRecordContractTests(BootstrapContractCase):
    """Task item 1, Python side: the cleanup record the
    bootstrap produces, walked field by field the way
    CleanupRecordTests walks a record the old setup produced,
    plus the shape and containment rules the native reviewer
    pinned for the C parser (version 2, a forges list, the
    four per forge fields with their shapes, every game_file
    under the game folder, every backup under the data
    folder)."""

    def check_record_against_the_dll_contract(self, record):
        self.assertEqual(record["version"], 2)
        self.assertIsInstance(record["forges"], list)
        self.assertGreaterEqual(len(record["forges"]), 1)
        for entry in record["forges"]:
            self.assertIsInstance(entry["game_file"], str)
            self.assertTrue(entry["game_file"])
            self.assertIsInstance(entry["backup"], str)
            self.assertTrue(entry["backup"])
            self.assertTrue(
                is_64_hex(entry["vanilla_sha256"]),
                entry["vanilla_sha256"])
            applied = entry["applied_sha256"]
            self.assertTrue(
                applied == "" or is_64_hex(applied), applied)
            self.assertTrue(
                is_under(entry["game_file"], self.game),
                entry["game_file"])
            self.assertTrue(
                is_under(entry["backup"], self.data),
                entry["backup"])

    def test_bootstrapped_record_matches_the_dll_contract(self):
        record = self.bootstrap_and_apply()
        self.check_record_against_the_dll_contract(record)
        self.assertEqual(len(record["forges"]), 1)
        entry = record["forges"][0]
        self.assertEqual(entry["forge"], FORGE_REL)
        self.assertEqual(entry["game_file"], str(self.forge_file))
        self.assertEqual(
            entry["vanilla_sha256"],
            hashlib.sha256(self.vanilla_bytes).hexdigest())
        # after an apply, the recorded build is the file now
        # in the game folder, and the backup on disk hashes
        # to the recorded vanilla hash
        self.assertEqual(entry["applied_sha256"],
                         sha256_file(self.forge_file))
        self.assertEqual(entry["state"], "applied")
        backup = Path(entry["backup"])
        self.assertTrue(backup.exists())
        self.assertEqual(sha256_file(backup),
                         entry["vanilla_sha256"])

    def test_bootstrapped_record_matches_the_dlls_text_format(self):
        # The same text scan test_the_record_matches_the_dlls_
        # text_format in test_setup.py runs against a record
        # the old setup and a real apply produced, run here
        # against the record the bootstrap and a real sync
        # produced: the DLL reads cleanup.json with a
        # structural parser, so the field names, the string
        # shapes, the hash shapes and the version are the
        # contract, and this walks the file's exact text field
        # by field against the JSON the writer meant to write.
        record = self.bootstrap_and_apply()
        text = (self.data / "cleanup.json").read_bytes() \
            .decode("utf-8")
        parsed = json.loads(text)
        self.assertEqual(parsed, record)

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
            self.assertEqual(applied, sha256_file(self.forge_file))
            self.assertEqual(entry["state"], "applied")
        self.check_record_against_the_dll_contract(record)

    def test_restored_bootstrapped_record_still_matches(self):
        # After a restore the entry's applied hash is the
        # empty string; that shape is part of the contract
        # too, and the bootstrapped record must keep it.
        self.bootstrap_and_apply()
        result = Handler(self.game, FORGE_REL, self.data).restore()
        self.assertTrue(result.ok, result.message)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.vanilla_bytes)
        record = read_cleanup_record(self.data)
        self.assertEqual(record["forges"][0]["applied_sha256"], "")
        self.assertEqual(record["forges"][0]["state"], "idle")
        self.check_record_against_the_dll_contract(record)


@unittest.skipIf(ON_WINDOWS, POSIX_SKIP)
@unittest.skipUnless(COMPILER,
                     "no C compiler (cc, clang or gcc) on PATH")
class BootstrapNativeHarnessTests(BootstrapContractCase):
    """Task item 1, native side: the bootstrapped record fed
    to the real C parser through the harness parse mode, the
    same route NativeRecordContractTests uses for a record
    the handler wrote after an old style setup. The harness
    does expose this route (run_harness.sh parse FILE), so
    nothing here is a Python only stand-in for the parser."""

    def parse_with_the_dll_parser(self, record_path):
        result = subprocess.run(
            ["sh", str(HARNESS_SCRIPT), "parse", str(record_path)],
            capture_output=True, text=True, timeout=900)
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
        # The same comparison NativeRecordContractTests makes.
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

    def test_the_dll_parser_reads_the_bootstrapped_record(self):
        record = self.bootstrap_and_apply()
        fields = self.parse_with_the_dll_parser(
            self.data / "cleanup.json")
        self.check_record_matches(record, fields)
        # And the restored shape, with its empty applied hash,
        # parses back with the same fields.
        result = Handler(self.game, FORGE_REL, self.data).restore()
        self.assertTrue(result.ok, result.message)
        record = read_cleanup_record(self.data)
        self.assertEqual(record["forges"][0]["applied_sha256"], "")
        fields = self.parse_with_the_dll_parser(
            self.data / "cleanup.json")
        self.check_record_matches(record, fields)


class BootstrapInstallRecordTests(BootstrapContractCase):
    """Task items 2 and 3, record side: the bootstrap's
    cleanup record carries the install fields (program_dir,
    dll, dll_sha256) with the hash of the DLL as it sits in
    the game folder, and the config record the bootstrap
    writes next to the program parses with
    firstrun.read_config in exactly the shape the old setup
    wrote."""

    def test_cleanup_record_carries_the_install_fields(self):
        record = self.bootstrap_and_apply()
        self.assertEqual(record["program_dir"], str(self.base))
        self.assertEqual(record["dll"],
                         str(self.game / firstrun.DLL_NAME))
        self.assertEqual(
            record["dll_sha256"],
            hashlib.sha256(self.dll_bytes).hexdigest())
        self.assertEqual(
            record["dll_sha256"],
            sha256_file(self.game / firstrun.DLL_NAME))
        self.assertEqual(record["game_dir"], str(self.game))
        self.assertEqual(record["data_dir"], str(self.data))

    def test_config_record_parses_and_matches_the_setup_shape(self):
        self.bootstrap_and_apply()
        config = firstrun.read_config(self.base)
        self.assertIsNotNone(config)
        self.assertEqual(
            set(config),
            {"version", "game_dir", "forge", "data_dir",
             "program_dir", "dll", "dll_sha256", "sync_contract"})
        self.assertEqual(config["version"],
                         firstrun.CONFIG_VERSION)
        self.assertEqual(config["game_dir"], str(self.game))
        self.assertEqual(config["forge"], FORGE_REL)
        self.assertIsNone(config["data_dir"])
        self.assertEqual(config["program_dir"], str(self.base))
        self.assertEqual(config["dll"],
                         str(self.game / firstrun.DLL_NAME))
        self.assertEqual(
            config["dll_sha256"],
            hashlib.sha256(self.dll_bytes).hexdigest())
        self.assertEqual(config["sync_contract"],
                         firstrun.SYNC_CONTRACT_VERSION)
        # the config and the cleanup record agree on the
        # install fields, so either one can prove the DLL
        record = read_cleanup_record(self.data)
        for field in ("game_dir", "program_dir", "dll",
                      "dll_sha256"):
            self.assertEqual(config[field], record[field],
                             field)


class BootstrapUninstallTests(BootstrapContractCase):
    """Task item 3, removal side: the uninstall path
    (the CLI uninstall command, which restores the forges,
    then runs firstrun.remove_setup, then removes
    ForgeHand's own state files) acts on a bootstrapped
    install end to end."""

    def test_uninstall_acts_on_a_bootstrapped_install(self):
        self.bootstrap_and_apply()
        payload = self.data / "Mods" / PAYLOAD_NAME
        payload_bytes = payload.read_bytes()
        rc, out = self.run_cli(["uninstall"])
        self.assertEqual(rc, 0, out)
        # forges restored to the vanilla bytes, hash proven
        self.assertEqual(self.forge_file.read_bytes(),
                         self.vanilla_bytes)
        self.assertEqual(
            sha256_file(self.forge_file),
            hashlib.sha256(self.vanilla_bytes).hexdigest())
        # the DLL is removed
        self.assertFalse((self.game / firstrun.DLL_NAME).exists())
        # the records are removed: no config next to the
        # program, and no cleanup record in the data folder
        self.assertIsNone(firstrun.read_config(self.base))
        self.assertFalse(
            (self.data / handler_module.CLEANUP_NAME).exists())
        self.assertIsNone(read_cleanup_record(self.data))
        # the user's payloads are kept, byte for byte
        self.assertTrue(payload.exists())
        self.assertEqual(payload.read_bytes(), payload_bytes)


class BootstrapAbsencePathTests(BootstrapContractCase):
    """Task item 4: the absence path inputs are complete.
    After a bootstrap plus an apply, deleting the program
    folder leaves the DLL everything fh_absence_stage1 and
    fh_absence_stage2 read: the cleanup record, the journals
    under the names fh_journal_path_for derives (journal.json
    for the default forge, journal-<stem>.json for every
    other forge), the backups the record names, and the log,
    with every file in the data folder accounted for by
    fh_file_is_accounted's rules."""

    def apply_root_forge(self):
        from test_forgehand import (build_root_fixture_forge,
                                    root_mod_payload)
        root_file = self.game / ROOT_FORGE_REL
        build_root_fixture_forge(root_file)
        root_vanilla = root_file.read_bytes()
        payload = self.tmp / ROOT_PAYLOAD_NAME
        payload.write_bytes(
            root_mod_payload({777: b"ROOTED" * 20}))
        result = Handler(self.game, ROOT_FORGE_REL,
                         self.data).apply([payload])
        self.assertTrue(result.ok, result.message)
        self.assertNotEqual(root_file.read_bytes(), root_vanilla)
        return root_file

    def accounted_names(self, record):
        """The file names fh_file_is_accounted accounts for,
        replicated from fh_cleanup.c: the cleanup record, the
        absence mark, the lock file and the log file (the
        fh_paths fields), each listed forge's backup, and
        each listed forge's journal under its derived name.
        Anything under Mods is accounted for too, and kept."""
        names = {handler_module.CLEANUP_NAME,
                 handler_module.ABSENT_MARK_NAME,
                 handler_module.LOCK_NAME,
                 handler_module.LOG_NAME}
        for entry in record["forges"]:
            names.add(Path(entry["backup"]).name)
            names.add(journal_name_for(entry["game_file"],
                                       self.game))
        return names

    def test_absence_inputs_survive_deleting_the_program_folder(self):
        self.bootstrap_and_apply()
        self.apply_root_forge()
        record = read_cleanup_record(self.data)
        self.assertEqual(len(record["forges"]), 2)
        # the derivation itself, pinned both ways: the
        # default forge keeps journal.json, the root forge
        # gets journal-<stem>.json
        by_forge = {entry["forge"]: entry
                    for entry in record["forges"]}
        self.assertEqual(
            journal_name_for(by_forge[FORGE_REL]["game_file"],
                             self.game),
            "journal.json")
        self.assertEqual(
            journal_name_for(
                by_forge[ROOT_FORGE_REL]["game_file"], self.game),
            "journal-datapc_root.forge.json")

        # Delete the program folder, config and all: the
        # absence path's trigger, and the state it works
        # from has to be complete without it.
        shutil.rmtree(self.base)
        self.assertIsNone(firstrun.read_config(self.base))

        record = read_cleanup_record(self.data)
        self.assertIsNotNone(record)
        self.assertEqual(len(record["forges"]), 2)
        # the cleanup record, under the name the DLL derives
        self.assertTrue(
            (self.data / handler_module.CLEANUP_NAME).exists())
        # the log, under its name
        self.assertTrue(
            (self.data / handler_module.LOG_NAME).exists())
        # the journals, under exactly their derived names
        self.assertTrue((self.data / "journal.json").exists())
        self.assertTrue(
            (self.data / "journal-datapc_root.forge.json")
            .exists())
        # every backup the record names is present and
        # hashes to its recorded vanilla hash
        for entry in record["forges"]:
            backup = Path(entry["backup"])
            self.assertTrue(backup.exists(), entry["backup"])
            self.assertEqual(sha256_file(backup),
                             entry["vanilla_sha256"])
            self.assertTrue(is_under(entry["game_file"],
                                     self.game))
            self.assertTrue(is_under(entry["backup"],
                                     self.data))
        # the payload under Mods is still there: accounted
        # for, and kept by the absence path, never deleted
        self.assertTrue(
            (self.data / "Mods" / PAYLOAD_NAME).exists())
        # and nothing else is in the data folder that the
        # native stage code cannot account for: every file
        # there is the record, a journal, a backup, the log,
        # or a payload under Mods
        accounted = self.accounted_names(record)
        for path in sorted(self.data.rglob("*")):
            if not path.is_file():
                continue
            if self.data / "Mods" in path.parents:
                continue
            self.assertIn(path.name, accounted, str(path))


if __name__ == "__main__":
    unittest.main()
