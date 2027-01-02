"""Tests for the ForgeHand handler and watcher.

The fixture is a small synthetic forge in the stock layout, built
by hand in this file, whose moddable entries hold real resource
containers. Everything runs in a temporary folder: a fake game
folder, mod payload files, and the handler data folder.

The real file check at the bottom is env-gated and works on copies
in a temporary folder only. The samples folder is read, never
written.
"""
import hashlib
import json
import os
import shutil
import stat
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from forgeprobe.container import DataContainer, Resource
from forgeprobe.forge import Forge
from forgehand.handler import (Handler, RunLock, backup_path_for,
                               clear_readonly, forge_key,
                               read_cleanup_record, sha256_file,
                               write_cleanup_record)
from forgehand.multiforge import MultiForgeSync
from forgehand.watcher import ModsWatcher

MAGIC = b"scimitar"
FORGE_REL = "dlc_14/DataPC_14_dlc.forge"


def make_resource(fid, name, data, chash=0x1234ABCD):
    body = struct.pack("<BQI", 1, fid, chash) + data
    return Resource(fid, 0, chash, name.encode(), b"\x00", body)


def container_bytes(resources):
    return DataContainer(list(resources)).rebuild()


def build_fixture_forge(path: Path):
    """A stock style forge with two container entries to mod."""
    cont_a = container_bytes([
        make_resource(111, "First", b"alpha" * 20),
        make_resource(222, "Second", b"beta" * 20),
    ])
    cont_b = container_bytes([
        make_resource(555, "Other", b"gamma" * 20),
    ])
    entries = [
        (16, "GlobalMetaFile", b"\x01\x02\x03\x04" * 8),
        (68321707594, "ACVI_Test_A", Forge.build_payload(cont_a)),
        (68321707595, "ACVI_Test_B", Forge.build_payload(cont_b)),
        (17, "PrefetchingFileInfos", b"PREFETCH" * 100),
    ]
    write_forge_file(path, entries)


def build_root_fixture_forge(path: Path):
    """A second forge, the kind that sits in the game folder root.

    It has an entry of its own (ACVI_Root_A) and one entry name it
    shares with the dlc_14 fixture (ACVI_Test_A), which is what
    makes a name-only payload for that entry ambiguous.
    """
    cont_root = container_bytes([
        make_resource(777, "RootFirst", b"root" * 20),
        make_resource(888, "RootSecond", b"second" * 15),
    ])
    cont_shared = container_bytes([
        make_resource(999, "SharedRes", b"shared" * 20),
    ])
    entries = [
        (16, "GlobalMetaFile", b"\x01\x02\x03\x04" * 8),
        (68321707600, "ACVI_Root_A", Forge.build_payload(cont_root)),
        (68321707601, "ACVI_Test_A", Forge.build_payload(cont_shared)),
        (17, "PrefetchingFileInfos", b"PREFETCH" * 100),
    ]
    write_forge_file(path, entries)


def write_forge_file(path: Path, entries):
    """Write a stock style forge holding the given entries.

    entries is a list of (file_id, name, stored payload bytes)."""
    count = len(entries)
    dh_at = 1050
    sec_at = dh_at + 44
    idx_at = sec_at + 48
    extra = 1  # stock files carry one extra zero record per table
    name_at = idx_at + (count + extra) * 20
    gap = b"\x00" * 64
    first_payload = name_at + (count + extra) * 192 + len(gap)

    offsets = []
    pos = first_payload
    for _fid, _name, blob in entries:
        offsets.append(pos)
        pos += len(blob)
    padding = (-pos) % 32768

    header = bytearray(dh_at)
    header[0:8] = MAGIC
    struct.pack_into("<i", header, 9, 27)
    struct.pack_into("<q", header, 13, dh_at)
    struct.pack_into("<I", header, 20, 4096)
    struct.pack_into("<I", header, 28, 256)
    dh1 = struct.pack("<i4iqiiq", count, 2, 0, 0, 0, -1, 5000, 1, sec_at)
    dh2 = struct.pack("<iiqqiiqq", count, 2, idx_at, -1, 0, count,
                      name_at, name_at + (count + extra) * 192)
    with path.open("wb") as f:
        f.write(header)
        f.write(dh1)
        f.write(dh2)
        for (fid, _n, blob), off in zip(entries, offsets):
            f.write(struct.pack("<qqi", off, fid, len(blob)))
        f.write(b"\x00" * 20)
        for fid, name, blob in entries:
            rec = bytearray(192)
            struct.pack_into("<i", rec, 0, len(blob))
            raw = name.encode()
            rec[44:44 + len(raw)] = raw
            f.write(rec)
        f.write(b"\x00" * 192)
        f.write(gap)
        for _fid, _n, blob in entries:
            f.write(blob)
        f.write(b"\x00" * padding)


def mod_payload(changes):
    """A modded copy of fixture entry 1's container.

    changes maps file_id to replacement data (the part after the
    13 byte body header)."""
    resources = []
    for fid, name, data in ((111, "First", b"alpha" * 20),
                            (222, "Second", b"beta" * 20)):
        resources.append(make_resource(fid, name, changes.get(fid, data)))
    return container_bytes(resources)


def root_mod_payload(changes):
    """A modded copy of the root fixture entry 1's container.

    changes maps file_id to replacement data, as in mod_payload."""
    resources = []
    for fid, name, data in ((777, "RootFirst", b"root" * 20),
                            (888, "RootSecond", b"second" * 15)):
        resources.append(make_resource(fid, name, changes.get(fid, data)))
    return container_bytes(resources)


class HandlerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        self.forge_file = self.game / FORGE_REL
        self.forge_file.parent.mkdir(parents=True)
        build_fixture_forge(self.forge_file)
        self.original_bytes = self.forge_file.read_bytes()
        self.mods = self.tmp / "mods"
        self.mods.mkdir()
        self.handler = Handler(self.game, FORGE_REL,
                               data_dir=self.tmp / "data")

    def write_mod(self, name, data):
        p = self.mods / name
        p.write_bytes(data)
        return p

    def entry_container(self, number):
        fg = Forge.open(self.forge_file)
        return DataContainer.parse(fg.extract_entry(fg.entries[number]))

    def test_apply_then_restore_returns_original_bytes(self):
        mod = self.write_mod("0001_-_ACVI_Test_A.data",
                             mod_payload({111: b"CHANGED" * 20}))
        result = self.handler.apply([mod])
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.entries_changed, [1])
        changed = self.entry_container(1)
        self.assertIn(b"CHANGED", changed.get(111).body)
        self.assertNotEqual(self.forge_file.read_bytes(),
                            self.original_bytes)
        back = self.handler.restore()
        self.assertTrue(back.ok, back.message)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)

    def test_conflict_goes_to_later_mod_and_is_logged(self):
        # two payload names that both resolve to entry 1: the
        # numbered community name, and a bare entry number
        first = self.write_mod("0001_-_ACVI_Test_A.data",
                               mod_payload({111: b"FIRST" * 30}))
        second = self.write_mod("0001.data",
                                mod_payload({111: b"SECOND" * 30}))
        result = self.handler.apply([first, second])
        self.assertTrue(result.ok, result.message)
        self.assertEqual(len(result.conflicts), 1)
        conflict = result.conflicts[0]
        self.assertEqual(conflict.file_id, 111)
        self.assertEqual(conflict.winner, "0001.data")
        body = self.entry_container(1).get(111).body
        self.assertIn(b"SECOND", body)
        log_text = self.handler.log_path.read_text(encoding="utf-8")
        self.assertIn("conflict in entry 1", log_text)
        self.assertIn("0001.data", log_text)

    def test_failed_apply_unknown_entry_leaves_file_untouched(self):
        mod = self.write_mod("9999_-_NoSuchEntry.data",
                             mod_payload({111: b"X" * 50}))
        result = self.handler.apply([mod])
        self.assertFalse(result.ok)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)

    def test_failed_apply_bad_payload_leaves_file_untouched(self):
        mod = self.write_mod("0001_-_ACVI_Test_A.data",
                             b"this is not a resource container")
        result = self.handler.apply([mod])
        self.assertFalse(result.ok)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)

    def test_reapply_rebuilds_from_vanilla(self):
        mod_a = self.write_mod("0001_-_ACVI_Test_A.data",
                               mod_payload({111: b"AAAA" * 40}))
        self.assertTrue(self.handler.apply([mod_a]).ok)
        mod_b = self.write_mod("0001_-_ACVI_Test_A.data",
                               mod_payload({222: b"BBBB" * 40}))
        self.assertTrue(self.handler.apply([mod_b]).ok)
        container = self.entry_container(1)
        # the second apply started from vanilla again: resource 111
        # is back to stock, only 222 carries the new change
        self.assertIn(b"alpha", container.get(111).body)
        self.assertIn(b"BBBB", container.get(222).body)

    def test_restore_with_damaged_backup_fails_safely(self):
        mod = self.write_mod("0001_-_ACVI_Test_A.data",
                             mod_payload({111: b"CHANGED" * 20}))
        self.assertTrue(self.handler.apply([mod]).ok)
        applied_bytes = self.forge_file.read_bytes()
        backup = self.handler.backup_path
        data = bytearray(backup.read_bytes())
        data[5000] ^= 0xFF
        backup.write_bytes(bytes(data))
        result = self.handler.restore()
        self.assertFalse(result.ok)
        self.assertIn("does not match its recorded hash",
                      result.message)
        self.assertEqual(self.forge_file.read_bytes(), applied_bytes)

    def test_status_lines_follow_the_state(self):
        before = "\n".join(self.handler.status())
        self.assertIn("has not changed this game", before)
        mod = self.write_mod("0001_-_ACVI_Test_A.data",
                             mod_payload({111: b"CHANGED" * 20}))
        self.assertTrue(self.handler.apply([mod]).ok)
        applied = "\n".join(self.handler.status())
        self.assertIn("built by ForgeHand is in place", applied)
        self.assertIn("0001_-_ACVI_Test_A.data", applied)
        self.assertTrue(self.handler.restore().ok)
        restored = "\n".join(self.handler.status())
        self.assertIn("the vanilla forge is in place", restored)

    def test_interrupted_apply_is_recovered(self):
        mod = self.write_mod("0001_-_ACVI_Test_A.data",
                             mod_payload({111: b"CHANGED" * 20}))
        self.assertTrue(self.handler.apply([mod]).ok)
        # fake a crash mid swap: journal says applying, the game
        # file holds neither the pending build nor vanilla
        journal = self.handler._read_journal()
        journal["state"] = "applying"
        journal["pending_sha256"] = "0" * 64
        self.handler._write_journal(journal)
        result = self.handler.restore()
        self.assertTrue(result.ok, result.message)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)

    def test_log_lines_end_with_a_plain_newline(self):
        # The log's bytes are LF ended on every system: the
        # write goes through with newline="", so a platform
        # whose text mode translates line endings cannot put
        # \r\n (or worse) into it.
        self.handler.log("a plain message")
        raw = self.handler.log_path.read_bytes()
        self.assertNotIn(b"\r", raw)
        self.assertTrue(raw.endswith(b"a plain message\n"))

    def test_clear_readonly_makes_a_file_writable(self):
        import stat
        path = self.tmp / "readonly.txt"
        path.write_bytes(b"x")
        path.chmod(stat.S_IREAD)
        try:
            self.assertFalse(
                os.stat(path).st_mode & stat.S_IWRITE)
            clear_readonly(path)
            self.assertTrue(
                os.stat(path).st_mode & stat.S_IWRITE)
        finally:
            path.chmod(stat.S_IREAD | stat.S_IWRITE)

    def test_restore_replaces_a_readonly_forge(self):
        # A read-only game forge cannot be replaced on
        # Windows, which would strand the restore; the swap
        # clears the flag on the file it replaces first. The
        # round trip below is the flow that must survive it.
        import stat
        mod = self.write_mod("0001_-_ACVI_Test_A.data",
                             mod_payload({111: b"CHANGED" * 20}))
        self.assertTrue(self.handler.apply([mod]).ok)
        self.forge_file.chmod(stat.S_IREAD)
        try:
            result = self.handler.restore()
            self.assertTrue(result.ok, result.message)
            self.assertEqual(self.forge_file.read_bytes(),
                             self.original_bytes)
        finally:
            if self.forge_file.exists():
                self.forge_file.chmod(stat.S_IREAD | stat.S_IWRITE)


class SyncTests(unittest.TestCase):
    """The launch trigger: sync the forge with the mods folder."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-sync-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        self.forge_file = self.game / FORGE_REL
        self.forge_file.parent.mkdir(parents=True)
        build_fixture_forge(self.forge_file)
        self.original_bytes = self.forge_file.read_bytes()
        self.mods = self.tmp / "mods"
        self.mods.mkdir()
        self.handler = Handler(self.game, FORGE_REL,
                               data_dir=self.tmp / "data")

    def write_mod(self, name, data):
        p = self.mods / name
        p.write_bytes(data)
        return p

    def test_sync_applies_then_reports_unchanged(self):
        self.write_mod("0001_-_ACVI_Test_A.data",
                       mod_payload({111: b"CHANGED" * 20}))
        first = self.handler.sync(self.mods)
        self.assertTrue(first.ok, first.message)
        self.assertEqual(first.action, "applied")
        built = self.forge_file.read_bytes()
        self.assertNotEqual(built, self.original_bytes)
        second = self.handler.sync(self.mods)
        self.assertTrue(second.ok, second.message)
        self.assertEqual(second.action, "none")
        self.assertEqual(self.forge_file.read_bytes(), built)

    def test_sync_restores_when_the_mods_folder_empties(self):
        mod = self.write_mod("0001_-_ACVI_Test_A.data",
                             mod_payload({111: b"CHANGED" * 20}))
        self.assertEqual(self.handler.sync(self.mods).action,
                         "applied")
        mod.unlink()
        result = self.handler.sync(self.mods)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.action, "restored")
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)

    def test_sync_rebuilds_when_a_mod_changes(self):
        mod = self.write_mod("0001_-_ACVI_Test_A.data",
                             mod_payload({111: b"CHANGED" * 20}))
        self.assertEqual(self.handler.sync(self.mods).action,
                         "applied")
        mod.write_bytes(mod_payload({111: b"AGAIN" * 24}))
        result = self.handler.sync(self.mods)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.action, "applied")

    def test_sync_command_syncs(self):
        from forgehand.cli import main
        self.write_mod("0001_-_ACVI_Test_A.data",
                       mod_payload({111: b"CHANGED" * 20}))
        rc = main(["--game", str(self.game), "--forge", FORGE_REL,
                   "--data-dir", str(self.tmp / "data"),
                   "sync", "--mods", str(self.mods)])
        self.assertEqual(rc, 0)
        self.assertNotEqual(self.forge_file.read_bytes(),
                            self.original_bytes)


ROOT_REL = "DataPC.forge"


class MultiForgeSyncTests(unittest.TestCase):
    """Multi-forge sync: payloads route to the forge that holds
    their entry, across every forge in the game folder."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-multi-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        self.dlc_file = self.game / FORGE_REL
        self.dlc_file.parent.mkdir(parents=True)
        build_fixture_forge(self.dlc_file)
        self.root_file = self.game / ROOT_REL
        build_root_fixture_forge(self.root_file)
        self.dlc_original = self.dlc_file.read_bytes()
        self.root_original = self.root_file.read_bytes()
        self.mods = self.tmp / "mods"
        self.mods.mkdir()
        self.data = self.tmp / "data"
        self.syncer = MultiForgeSync(self.game, data_dir=self.data)

    def write_mod(self, name, data):
        p = self.mods / name
        p.write_bytes(data)
        return p

    def entry_container(self, forge_file, number):
        fg = Forge.open(forge_file)
        return DataContainer.parse(fg.extract_entry(fg.entries[number]))

    def log_text(self):
        path = self.data / "forgehand.log"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def test_payloads_route_to_the_right_forge(self):
        self.write_mod("0001_-_ACVI_Test_A.data",
                       mod_payload({111: b"CHANGED" * 20}))
        self.write_mod("0001_-_ACVI_Root_A.data",
                       root_mod_payload({777: b"ROOTED" * 20}))
        result = self.syncer.sync(self.mods)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.action, "applied")
        self.assertEqual(result.refused, [])
        dlc = self.entry_container(self.dlc_file, 1)
        self.assertIn(b"CHANGED", dlc.get(111).body)
        root = self.entry_container(self.root_file, 1)
        self.assertIn(b"ROOTED", root.get(777).body)
        # each forge has its own journal and backup; the default
        # forge keeps the original journal name. The other
        # forge's names use the folded forge identity (slashes
        # normalized, case folded), so the same forge named in
        # a different case cannot get a second journal or
        # backup of its own
        self.assertTrue((self.data / "journal.json").exists())
        self.assertTrue(
            (self.data / "journal-datapc.forge.json").exists())
        backups = {p.name for p in (self.data / "backup").iterdir()}
        self.assertEqual(
            backups,
            {"dlc_14__datapc_14_dlc.forge.vanilla",
             "datapc.forge.vanilla"})

    def test_ambiguous_payloads_are_refused_and_the_rest_apply(self):
        # ACVI_Test_A is an entry in both forges, so a name-only
        # payload does not say which forge it belongs to; a bare
        # entry number has the same problem
        self.write_mod("ACVI_Test_A.data",
                       mod_payload({111: b"X" * 50}))
        self.write_mod("0002.data", mod_payload({111: b"X" * 50}))
        self.write_mod("0001_-_ACVI_Test_A.data",
                       mod_payload({111: b"CHANGED" * 20}))
        result = self.syncer.sync(self.mods)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.action, "applied")
        self.assertEqual({r.name for r in result.refused},
                         {"ACVI_Test_A.data", "0002.data"})
        dlc = self.entry_container(self.dlc_file, 1)
        self.assertIn(b"CHANGED", dlc.get(111).body)
        self.assertEqual(self.root_file.read_bytes(),
                         self.root_original)
        log = self.log_text()
        self.assertIn("ACVI_Test_A.data", log)
        self.assertIn("matches more than one place", log)

    def test_unknown_payload_is_refused_and_nothing_changes(self):
        self.write_mod("0007_-_NoSuchThing.data",
                       mod_payload({111: b"X" * 50}))
        result = self.syncer.sync(self.mods)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.action, "none")
        self.assertEqual([r.name for r in result.refused],
                         ["0007_-_NoSuchThing.data"])
        self.assertEqual(self.dlc_file.read_bytes(),
                         self.dlc_original)
        self.assertEqual(self.root_file.read_bytes(),
                         self.root_original)
        self.assertIn("no forge in the game folder holds",
                      self.log_text())

    def test_empty_mods_folder_restores_every_forge(self):
        dlc_mod = self.write_mod(
            "0001_-_ACVI_Test_A.data",
            mod_payload({111: b"CHANGED" * 20}))
        root_mod = self.write_mod(
            "0001_-_ACVI_Root_A.data",
            root_mod_payload({777: b"ROOTED" * 20}))
        self.assertEqual(self.syncer.sync(self.mods).action,
                         "applied")
        dlc_mod.unlink()
        root_mod.unlink()
        result = self.syncer.sync(self.mods)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.action, "restored")
        self.assertEqual(
            sha256_file(self.dlc_file),
            hashlib.sha256(self.dlc_original).hexdigest())
        self.assertEqual(
            sha256_file(self.root_file),
            hashlib.sha256(self.root_original).hexdigest())
        self.assertEqual(self.dlc_file.read_bytes(),
                         self.dlc_original)
        self.assertEqual(self.root_file.read_bytes(),
                         self.root_original)

    def test_removing_one_payload_restores_only_its_forge(self):
        self.write_mod("0001_-_ACVI_Test_A.data",
                       mod_payload({111: b"CHANGED" * 20}))
        root_mod = self.write_mod(
            "0001_-_ACVI_Root_A.data",
            root_mod_payload({777: b"ROOTED" * 20}))
        self.assertEqual(self.syncer.sync(self.mods).action,
                         "applied")
        built_dlc = self.dlc_file.read_bytes()
        root_mod.unlink()
        result = self.syncer.sync(self.mods)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.action, "restored")
        self.assertEqual(self.root_file.read_bytes(),
                         self.root_original)
        self.assertEqual(self.dlc_file.read_bytes(), built_dlc)

    def test_second_sync_is_a_no_op(self):
        self.write_mod("0001_-_ACVI_Test_A.data",
                       mod_payload({111: b"CHANGED" * 20}))
        self.write_mod("0001_-_ACVI_Root_A.data",
                       root_mod_payload({777: b"ROOTED" * 20}))
        self.assertEqual(self.syncer.sync(self.mods).action,
                         "applied")
        dlc_built = self.dlc_file.read_bytes()
        root_built = self.root_file.read_bytes()
        result = self.syncer.sync(self.mods)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.action, "none")
        self.assertEqual(self.dlc_file.read_bytes(), dlc_built)
        self.assertEqual(self.root_file.read_bytes(), root_built)

    def test_discovery_skips_the_data_folder(self):
        data_in_game = self.game / "ForgeHandData"
        data_in_game.mkdir()
        shutil.copyfile(self.dlc_file, data_in_game / "build.forge")
        syncer = MultiForgeSync(self.game)
        self.assertEqual(syncer.discover_forges(),
                         [ROOT_REL, FORGE_REL])

    def make_dir_link(self, link, target):
        try:
            os.symlink(target, link, target_is_directory=True)
        except (OSError, NotImplementedError) as e:
            self.skipTest(f"this platform refused a directory "
                          f"link: {e}")

    def test_discovery_follows_a_linked_folder(self):
        # A library moved with a junction or symlink leaves whole
        # folders behind a link; the forges there are still game
        # forges and must be found.
        library = self.tmp / "library"
        library.mkdir()
        shutil.copyfile(self.root_file,
                        library / "DataPC_extra.forge")
        self.make_dir_link(self.game / "moved", library)
        self.assertEqual(self.syncer.discover_forges(),
                         [ROOT_REL, FORGE_REL,
                          "moved/DataPC_extra.forge"])

    def test_discovery_survives_a_link_cycle(self):
        # A link pointing back at an ancestor must not send the
        # walk around in circles, and the real forges are still
        # reported exactly once each.
        self.make_dir_link(self.dlc_file.parent / "loop", self.game)
        self.make_dir_link(self.game / "again", self.game)
        self.assertEqual(self.syncer.discover_forges(),
                         [ROOT_REL, FORGE_REL])

    def test_discovery_skips_the_data_folder_through_a_link(self):
        data_in_game = self.game / "ForgeHandData"
        data_in_game.mkdir()
        shutil.copyfile(self.dlc_file, data_in_game / "build.forge")
        self.make_dir_link(self.game / "data_link", data_in_game)
        syncer = MultiForgeSync(self.game)
        self.assertEqual(syncer.discover_forges(),
                         [ROOT_REL, FORGE_REL])

    def test_sync_command_without_forge_syncs_every_forge(self):
        from forgehand.cli import main
        self.write_mod("0001_-_ACVI_Test_A.data",
                       mod_payload({111: b"CHANGED" * 20}))
        self.write_mod("0001_-_ACVI_Root_A.data",
                       root_mod_payload({777: b"ROOTED" * 20}))
        rc = main(["--game", str(self.game),
                   "--data-dir", str(self.data),
                   "sync", "--mods", str(self.mods)])
        self.assertEqual(rc, 0)
        self.assertNotEqual(self.dlc_file.read_bytes(),
                            self.dlc_original)
        self.assertNotEqual(self.root_file.read_bytes(),
                            self.root_original)

    def test_sync_command_with_forge_stays_single(self):
        # With --forge, the sync is the old single-forge one: only
        # that forge is worked on, and every payload in the folder
        # is treated as meant for it, so a payload for another
        # forge fails the apply exactly as it always has.
        from forgehand.cli import main
        self.write_mod("0001_-_ACVI_Test_A.data",
                       mod_payload({111: b"CHANGED" * 20}))
        self.write_mod("0001_-_ACVI_Root_A.data",
                       root_mod_payload({777: b"ROOTED" * 20}))
        rc = main(["--game", str(self.game), "--forge", FORGE_REL,
                   "--data-dir", str(self.data),
                   "sync", "--mods", str(self.mods)])
        self.assertEqual(rc, 1)
        self.assertEqual(self.dlc_file.read_bytes(),
                         self.dlc_original)
        self.assertEqual(self.root_file.read_bytes(),
                         self.root_original)
        # and with only its own payload present, it applies as
        # before and still touches nothing else
        (self.mods / "0001_-_ACVI_Root_A.data").unlink()
        rc = main(["--game", str(self.game), "--forge", FORGE_REL,
                   "--data-dir", str(self.data),
                   "sync", "--mods", str(self.mods)])
        self.assertEqual(rc, 0)
        self.assertNotEqual(self.dlc_file.read_bytes(),
                            self.dlc_original)
        self.assertEqual(self.root_file.read_bytes(),
                         self.root_original)


class DataDirTests(unittest.TestCase):
    """The default data folder is ForgeHandData inside the
    game folder. The pre-rename folder, named ForgeHand, is
    adopted when it is the only one there, so an existing
    install keeps its backups, journals and cleanup record;
    it is never renamed out from under a deployed program."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-data-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        forge_file = self.game / FORGE_REL
        forge_file.parent.mkdir(parents=True)
        build_fixture_forge(forge_file)

    def test_default_data_folder_is_forgehanddata(self):
        handler = Handler(self.game, FORGE_REL)
        self.assertEqual(handler.data_dir,
                         self.game / "ForgeHandData")
        syncer = MultiForgeSync(self.game)
        self.assertEqual(syncer.data_dir,
                         self.game / "ForgeHandData")

    def test_legacy_data_folder_is_adopted(self):
        legacy = self.game / "ForgeHand"
        (legacy / "backup").mkdir(parents=True)
        (legacy / "journal.json").write_bytes(b"{}")
        (legacy / "backup" / "keep.vanilla").write_bytes(b"x")
        handler = Handler(self.game, FORGE_REL)
        self.assertEqual(handler.data_dir,
                         self.game / "ForgeHandData")
        self.assertFalse(legacy.exists())
        self.assertEqual(
            (handler.data_dir / "journal.json").read_bytes(),
            b"{}")
        self.assertTrue(
            (handler.data_dir / "backup" / "keep.vanilla")
            .exists())

    def test_new_data_folder_wins_over_legacy(self):
        legacy = self.game / "ForgeHand"
        legacy.mkdir()
        (legacy / "journal.json").write_bytes(b"old")
        new = self.game / "ForgeHandData"
        new.mkdir()
        handler = Handler(self.game, FORGE_REL)
        self.assertEqual(handler.data_dir, new)
        self.assertTrue(legacy.exists())

    def test_merged_legacy_folder_keeps_the_program_and_adopts_its_state(self):
        # The Vortex collision: the old data folder is also
        # the deployed program folder. Renaming it would move
        # the program, so the folder itself is not renamed and
        # the program files stay in it. The handler state in
        # it is another matter: the journal here stands for
        # the journals, backups, Mods contents and cleanup
        # record, and that state is adopted into the new
        # folder. Leaving it behind would orphan the vanilla
        # backups, and the next apply could back up a built
        # forge as the vanilla original.
        legacy = self.game / "ForgeHand"
        legacy.mkdir()
        (legacy / "forgehand.exe").write_bytes(b"program")
        (legacy / "journal.json").write_bytes(b"{}")
        handler = Handler(self.game, FORGE_REL)
        self.assertEqual(handler.data_dir,
                         self.game / "ForgeHandData")
        self.assertTrue((legacy / "forgehand.exe").exists())
        self.assertFalse((legacy / "journal.json").exists())
        self.assertEqual(
            (handler.data_dir / "journal.json").read_bytes(),
            b"{}")


class ForgeIdentityTests(unittest.TestCase):
    """One forge, one identity. On Windows the same forge can
    be named with either slash and in any letter case (a path
    the user typed against one the discovery walk found), and
    it must still get one journal, one build file and one
    backup, never two of each."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-ident-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        forge_file = self.game / FORGE_REL
        forge_file.parent.mkdir(parents=True)
        build_fixture_forge(forge_file)
        self.data = self.tmp / "data"

    def test_relpath_case_and_slashes_share_journal_and_backup(self):
        plain = Handler(self.game, FORGE_REL, self.data)
        shouting = Handler(self.game, "DLC_14\\DATAPC_14_DLC.FORGE",
                           self.data)
        self.assertEqual(plain.journal_path, shouting.journal_path)
        self.assertEqual(plain.build_path, shouting.build_path)
        self.assertEqual(plain.backup_path, shouting.backup_path)
        # the default forge keeps its plain names under any
        # case, so an existing data folder keeps working
        self.assertEqual(shouting.journal_path.name, "journal.json")
        self.assertEqual(shouting.build_path.name, "build.forge")

    def test_a_non_default_forge_shares_names_under_any_case(self):
        a = Handler(self.game, "dlc_99/Other.Forge", self.data)
        b = Handler(self.game, "DLC_99\\OTHER.FORGE", self.data)
        self.assertEqual(a.journal_path, b.journal_path)
        self.assertEqual(a.build_path, b.build_path)
        self.assertEqual(a.backup_path, b.backup_path)
        self.assertEqual(
            backup_path_for(self.data, "dlc_99/Other.Forge"),
            backup_path_for(self.data, "DLC_99/other.forge"))
        # the path used to open the forge keeps its own case;
        # only the identity is folded
        self.assertEqual(b.forge_path,
                         self.game / "DLC_99\\OTHER.FORGE")

    def test_journaled_forges_collapse_to_one_identity(self):
        # Two journal files naming the same forge in different
        # cases are one forge to the multi-forge sync, not
        # two: the sync's view of the journals is keyed by the
        # folded identity.
        self.data.mkdir(parents=True)
        (self.data / "journal.json").write_bytes(json.dumps(
            {"forge": FORGE_REL, "state": "applied"}
        ).encode("utf-8"))
        (self.data / "journal-other.json").write_bytes(json.dumps(
            {"forge": "DLC_14/DataPC_14_DLC.forge",
             "state": "applied"}).encode("utf-8"))
        found = MultiForgeSync(self.game,
                               self.data)._journaled_forges()
        self.assertEqual(len(found), 1)
        (rel, state), = found.values()
        self.assertEqual(state, "applied")
        self.assertEqual(forge_key(rel), forge_key(FORGE_REL))

    @unittest.skipUnless(
        sys.platform == "win32",
        "a differently cased path only names the same file "
        "on Windows")
    def test_a_cased_journal_still_restores_its_forge(self):
        # End to end, Windows only: a build applied under the
        # canonical name is restored by a sync whose only
        # knowledge of the forge is a journal naming it in a
        # different case. On a case sensitive file system the
        # cased name is a different path that is not there, so
        # the sync leaves it alone and this test cannot run;
        # the identity itself is pinned on every platform by
        # the tests above.
        handler = Handler(self.game, FORGE_REL, self.data)
        mods = self.tmp / "mods"
        mods.mkdir()
        (mods / "0001_-_ACVI_Test_A.data").write_bytes(
            mod_payload({111: b"CHANGED" * 20}))
        self.assertTrue(handler.apply(
            [mods / "0001_-_ACVI_Test_A.data"]).ok)
        original = self.game / FORGE_REL
        built = original.read_bytes()
        self.assertNotEqual(built, handler.backup_path.read_bytes())
        # recase the forge name inside the journal, and rename
        # nothing else: the journal file keeps the name the
        # canonical handler gave it
        journal = handler._read_journal()
        journal["forge"] = "DLC_14/DataPC_14_DLC.forge"
        handler.journal_path.write_bytes(
            json.dumps(journal).encode("utf-8"))
        syncer = MultiForgeSync(self.game, self.data)
        result = syncer.sync(self.tmp / "empty-mods")
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.action, "restored")
        self.assertEqual(original.read_bytes(),
                         handler.backup_path.read_bytes())


class WatcherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-watch-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        self.forge_file = self.game / FORGE_REL
        self.forge_file.parent.mkdir(parents=True)
        build_fixture_forge(self.forge_file)
        self.original_bytes = self.forge_file.read_bytes()
        self.mods = self.tmp / "mods"
        self.mods.mkdir()
        self.handler = Handler(self.game, FORGE_REL,
                               data_dir=self.tmp / "data")
        self.watcher = ModsWatcher(self.handler, self.mods,
                                   interval=0.01)

    def test_watcher_applies_then_restores(self):
        # empty folder: restore is a no-op, file stays vanilla
        self.assertTrue(self.watcher.poll_once())
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)
        # no change: no action
        self.assertFalse(self.watcher.poll_once())
        # drop a mod in: applied
        (self.mods / "0001_-_ACVI_Test_A.data").write_bytes(
            mod_payload({111: b"WATCHED" * 20}))
        self.assertTrue(self.watcher.poll_once())
        self.assertNotEqual(self.forge_file.read_bytes(),
                            self.original_bytes)
        # take it out again: vanilla restored
        (self.mods / "0001_-_ACVI_Test_A.data").unlink()
        self.assertTrue(self.watcher.poll_once())
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)

    def test_watcher_run_loop_stops(self):
        polls = self.watcher.run(max_polls=3)
        self.assertEqual(polls, 3)


@unittest.skipUnless(
    os.environ.get("FORGE_SAMPLE_VANILLA") and
    os.environ.get("FORGE_SAMPLE"),
    "set FORGE_SAMPLE_VANILLA and FORGE_SAMPLE to run")
class RealFileHandlerTests(unittest.TestCase):
    def test_real_mod_apply_and_restore(self):
        vanilla_src = Path(os.environ["FORGE_SAMPLE_VANILLA"])
        modded_src = Path(os.environ["FORGE_SAMPLE"])
        tmp = Path(tempfile.mkdtemp(prefix="forgehand-real-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        game = tmp / "game"
        forge_file = game / FORGE_REL
        forge_file.parent.mkdir(parents=True)
        shutil.copyfile(vanilla_src, forge_file)
        vanilla_hash = sha256_file(forge_file)
        self.assertEqual(vanilla_hash, sha256_file(vanilla_src))

        modded = Forge.open(modded_src)
        payload = modded.extract_entry(modded.entries[2185])
        mod_file = tmp / "2185_-_ACVI_CHR_P_JacobFrye.data"
        mod_file.write_bytes(payload)

        handler = Handler(game, FORGE_REL, data_dir=tmp / "data")
        result = handler.apply([mod_file])
        self.assertTrue(result.ok, result.message)
        fg = Forge.open(forge_file)
        self.assertEqual(fg.extract_entry(fg.entries[2185]), payload)
        states = {fg.verify_entry(e) for e in fg.entries}
        self.assertNotIn("broken", states)

        back = handler.restore()
        self.assertTrue(back.ok, back.message)
        self.assertEqual(sha256_file(forge_file), vanilla_hash)


def _windows_replace(src, dst):
    """os.replace with Windows semantics, for tests: replacing
    a read-only destination raises PermissionError there, where
    the real replace on Linux succeeds because only the
    folder's permissions matter. Writers that swap a file in
    through a temporary file have to clear the destination's
    read-only flag first (the backup and forge swap writers
    already did; these tests pin the journal, cleanup record
    and config writers to the same rule)."""
    if os.path.exists(dst) and \
            not (os.stat(dst).st_mode & stat.S_IWRITE):
        raise PermissionError(
            f"destination is read-only: {dst}")
    return _REAL_REPLACE(src, dst)


_REAL_REPLACE = os.replace


class WindowsReplaceSemanticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_cleanup_record_replaces_a_readonly_record(self):
        data_dir = self.tmp / "data"
        write_cleanup_record(data_dir, {"version": 1})
        record = data_dir / "cleanup.json"
        record.chmod(stat.S_IREAD)
        try:
            with mock.patch.object(os, "replace",
                                   _windows_replace):
                write_cleanup_record(data_dir, {"version": 2})
        finally:
            record.chmod(stat.S_IREAD | stat.S_IWRITE)
        self.assertEqual(read_cleanup_record(data_dir),
                         {"version": 2})

    def test_journal_replaces_a_readonly_journal(self):
        game = self.tmp / "game"
        game.mkdir()
        handler = Handler(game)
        handler.data_dir.mkdir(parents=True)
        handler.journal_path.write_text("{}", encoding="utf-8")
        handler.journal_path.chmod(stat.S_IREAD)
        try:
            with mock.patch.object(os, "replace",
                                   _windows_replace):
                handler._write_journal({"version": 1,
                                        "state": "idle"})
        finally:
            handler.journal_path.chmod(
                stat.S_IREAD | stat.S_IWRITE)
        journal = json.loads(
            handler.journal_path.read_bytes().decode("utf-8"))
        self.assertEqual(journal["state"], "idle")


from forgehand.handler import (HandlerError, expand_sources,
                               parse_payload_name)


def build_jacob_fixture_forge(path: Path, word):
    """A forge whose entry 1 is ACVI_CHR_U_JacobFrye.

    Two of these side by side reproduce the real install
    shape behind the dlc_12 and dlc_14 refusals: the same
    entry number and the same entry name in two forges."""
    cont = container_bytes([
        make_resource(111, "First", word * 20),
        make_resource(222, "Second", b"beta" * 20),
    ])
    entries = [
        (16, "GlobalMetaFile", b"\x01\x02\x03\x04" * 8),
        (68321707594, "ACVI_CHR_U_JacobFrye",
         Forge.build_payload(cont)),
        (17, "PrefetchingFileInfos", b"PREFETCH" * 100),
    ]
    write_forge_file(path, entries)


class SameNumberSameNameRoutingTests(unittest.TestCase):
    """A payload whose entry number and entry name exist in
    two forges at once (entries 2234 and 2235 on a real
    install, in both dlc_12 and dlc_14) is refused, never
    guessed, and both forges stay byte-untouched. The
    payloads used here settle nothing by content: the one
    resource that differs between the two fixture stocks is
    the one they change, so no unchanged resource can prove
    a forge. Payloads whose contents do prove a forge are
    covered by ContentRoutingTests."""

    REL_12 = "dlc_12/DataPC_12_dlc.forge"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-same-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        self.file_12 = self.game / self.REL_12
        self.file_12.parent.mkdir(parents=True)
        build_jacob_fixture_forge(self.file_12, b"alpha")
        self.file_14 = self.game / FORGE_REL
        self.file_14.parent.mkdir(parents=True)
        build_jacob_fixture_forge(self.file_14, b"omega")
        self.bytes_12 = self.file_12.read_bytes()
        self.bytes_14 = self.file_14.read_bytes()
        self.mods = self.tmp / "mods"
        self.mods.mkdir()
        self.data = self.tmp / "data"
        self.syncer = MultiForgeSync(self.game, data_dir=self.data)

    def write_mod(self, name, data):
        p = self.mods / name
        p.write_bytes(data)
        return p

    def log_text(self):
        path = self.data / "forgehand.log"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def test_numbered_payload_for_a_shared_entry_is_refused(self):
        self.write_mod("0001_-_ACVI_CHR_U_JacobFrye.data",
                       mod_payload({111: b"CHANGED" * 20}))
        result = self.syncer.sync(self.mods)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.action, "none")
        self.assertEqual([r.name for r in result.refused],
                         ["0001_-_ACVI_CHR_U_JacobFrye.data"])
        reason = result.refused[0].reason
        # the reason names both forges the entry lives in, so
        # the user can see why nothing was applied
        self.assertIn(self.REL_12, reason)
        self.assertIn(FORGE_REL, reason)
        self.assertIn("matches more than one place", reason)
        self.assertEqual(self.file_12.read_bytes(), self.bytes_12)
        self.assertEqual(self.file_14.read_bytes(), self.bytes_14)
        log = self.log_text()
        self.assertIn(self.REL_12, log)
        self.assertIn(FORGE_REL, log)

    def test_name_only_payload_for_a_shared_entry_is_refused(self):
        self.write_mod("ACVI_CHR_U_JacobFrye.data",
                       mod_payload({111: b"CHANGED" * 20}))
        result = self.syncer.sync(self.mods)
        self.assertTrue(result.ok, result.message)
        self.assertEqual([r.name for r in result.refused],
                         ["ACVI_CHR_U_JacobFrye.data"])
        reason = result.refused[0].reason
        self.assertIn(self.REL_12, reason)
        self.assertIn(FORGE_REL, reason)
        self.assertEqual(self.file_12.read_bytes(), self.bytes_12)
        self.assertEqual(self.file_14.read_bytes(), self.bytes_14)


def build_twin_fixture_forge(path: Path, first, second,
                             unique=False):
    """A forge whose entry 1 is ACVI_CHR_U_JacobFrye, in the
    shape the content routing tests need: resources 111 and
    222 differ between the dlc_12 and dlc_14 copies (the
    caller passes each forge's own bytes for them) and
    resource 333 is the same in both. With unique set, the
    forge also holds an entry 2 no other forge has."""
    cont = container_bytes([
        make_resource(111, "First", first),
        make_resource(222, "Second", second),
        make_resource(333, "Third", b"third" * 20),
    ])
    entries = [
        (16, "GlobalMetaFile", b"\x01\x02\x03\x04" * 8),
        (68321707594, "ACVI_CHR_U_JacobFrye",
         Forge.build_payload(cont)),
        (17, "PrefetchingFileInfos", b"PREFETCH" * 100),
    ]
    if unique:
        only = container_bytes([
            make_resource(444, "OnlyHere", b"unique" * 20),
        ])
        entries.insert(2, (68321707777, "ACVI_Only_In_14",
                           Forge.build_payload(only)))
    write_forge_file(path, entries)


def twin_payload(first, second, third=b"third" * 20):
    """A copy of the twin fixture's shared entry, with the
    given bytes in resources 111 and 222."""
    return container_bytes([
        make_resource(111, "First", first),
        make_resource(222, "Second", second),
        make_resource(333, "Third", third),
    ])


class ContentRoutingTests(unittest.TestCase):
    """Content routing for a payload whose entry lives in two
    forges: the payload is compared with each forge's own
    stock copy of the entry, and only an outright proof
    routes it. The two fixture forges hold the same entry
    number and name at entry 1, with resources 111 and 222
    differing between them and resource 333 the same."""

    REL_12 = "dlc_12/DataPC_12_dlc.forge"
    A_FIRST = b"alpha" * 20
    A_SECOND = b"apple" * 20
    B_FIRST = b"omega" * 20
    B_SECOND = b"orbit" * 20
    SHARED_NAME = "0001_-_ACVI_CHR_U_JacobFrye.data"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-content-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        self.file_12 = self.game / self.REL_12
        self.file_12.parent.mkdir(parents=True)
        build_twin_fixture_forge(self.file_12, self.A_FIRST,
                                 self.A_SECOND)
        self.file_14 = self.game / FORGE_REL
        self.file_14.parent.mkdir(parents=True)
        build_twin_fixture_forge(self.file_14, self.B_FIRST,
                                 self.B_SECOND, unique=True)
        self.bytes_12 = self.file_12.read_bytes()
        self.bytes_14 = self.file_14.read_bytes()
        self.mods = self.tmp / "mods"
        self.mods.mkdir()
        self.data = self.tmp / "data"
        self.syncer = MultiForgeSync(self.game, data_dir=self.data)

    def write_mod(self, name, data):
        p = self.mods / name
        p.write_bytes(data)
        return p

    def log_text(self):
        path = self.data / "forgehand.log"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def entry_container(self, forge_file, number):
        fg = Forge.open(forge_file)
        return DataContainer.parse(fg.extract_entry(fg.entries[number]))

    def test_content_match_routes_to_dlc_12(self):
        # resource 111 is carried with dlc_12's stock bytes,
        # where dlc_14's copy differs: that proves the payload
        # was made from dlc_12, and the change to 222 lands
        # there
        self.write_mod(self.SHARED_NAME,
                       twin_payload(self.A_FIRST, b"CHANGED" * 20))
        result = self.syncer.sync(self.mods)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.action, "applied")
        self.assertEqual(result.refused, [])
        cont = self.entry_container(self.file_12, 1)
        self.assertIn(b"CHANGED", cont.get(222).body)
        self.assertEqual(self.file_14.read_bytes(), self.bytes_14)
        log = self.log_text()
        self.assertIn("by content", log)
        self.assertIn(self.REL_12, log)

    def test_content_match_routes_to_dlc_14(self):
        self.write_mod(self.SHARED_NAME,
                       twin_payload(b"CHANGED" * 20, self.B_SECOND))
        result = self.syncer.sync(self.mods)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.action, "applied")
        self.assertEqual(result.refused, [])
        cont = self.entry_container(self.file_14, 1)
        self.assertIn(b"CHANGED", cont.get(111).body)
        self.assertEqual(self.file_12.read_bytes(), self.bytes_12)
        self.assertIn("by content", self.log_text())

    def test_mixed_content_is_refused(self):
        # resource 111 matches dlc_12's stock and resource 222
        # matches dlc_14's: the contents point at both forges,
        # so the payload is refused like before
        self.write_mod(self.SHARED_NAME,
                       twin_payload(self.A_FIRST, self.B_SECOND))
        result = self.syncer.sync(self.mods)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.action, "none")
        self.assertEqual([r.name for r in result.refused],
                         [self.SHARED_NAME])
        self.assertIn("contents match more than one",
                      result.refused[0].reason)
        self.assertEqual(self.file_12.read_bytes(), self.bytes_12)
        self.assertEqual(self.file_14.read_bytes(), self.bytes_14)

    def test_content_that_settles_nothing_is_refused(self):
        # both resources that differ between the stocks are
        # changed by the payload, so no unchanged resource can
        # prove a forge
        self.write_mod(self.SHARED_NAME,
                       twin_payload(b"NEWONE" * 20, b"NEWTWO" * 20))
        result = self.syncer.sync(self.mods)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.action, "none")
        self.assertEqual([r.name for r in result.refused],
                         [self.SHARED_NAME])
        self.assertIn("did not settle", result.refused[0].reason)
        self.assertEqual(self.file_12.read_bytes(), self.bytes_12)
        self.assertEqual(self.file_14.read_bytes(), self.bytes_14)

    def test_identical_stocks_cannot_be_settled_by_content(self):
        # when the two forges' copies of the entry are byte for
        # byte the same, no resource can ever differ, so even a
        # payload made from one of them proves nothing
        build_twin_fixture_forge(self.file_14, self.A_FIRST,
                                 self.A_SECOND, unique=True)
        self.bytes_14 = self.file_14.read_bytes()
        self.write_mod(self.SHARED_NAME,
                       twin_payload(self.A_FIRST, b"CHANGED" * 20))
        result = self.syncer.sync(self.mods)
        self.assertTrue(result.ok, result.message)
        self.assertEqual([r.name for r in result.refused],
                         [self.SHARED_NAME])
        self.assertIn("did not settle", result.refused[0].reason)
        self.assertEqual(self.file_12.read_bytes(), self.bytes_12)
        self.assertEqual(self.file_14.read_bytes(), self.bytes_14)

    def test_later_sync_compares_against_the_backup(self):
        # the first payload is proven for dlc_12 by resource
        # 222 and changes resource 111, so the game folder copy
        # of the entry no longer holds the stock bytes for 111;
        # the second payload keeps 111 at the stock bytes, and
        # it can only be proven against the backup, not against
        # the built forge in the game folder
        self.write_mod(self.SHARED_NAME,
                       twin_payload(b"CHANGED" * 20, self.A_SECOND))
        first = self.syncer.sync(self.mods)
        self.assertTrue(first.ok, first.message)
        self.assertEqual(first.action, "applied")
        self.assertEqual(first.refused, [])
        self.write_mod(self.SHARED_NAME,
                       twin_payload(self.A_FIRST, b"ALTERED" * 20))
        second = self.syncer.sync(self.mods)
        self.assertTrue(second.ok, second.message)
        self.assertEqual(second.refused, [])
        cont = self.entry_container(self.file_12, 1)
        self.assertIn(b"alpha", cont.get(111).body)
        self.assertIn(b"ALTERED", cont.get(222).body)
        self.assertEqual(self.file_14.read_bytes(), self.bytes_14)

    def test_entry_in_one_forge_only_routes_as_before(self):
        payload = container_bytes([
            make_resource(444, "OnlyHere", b"CHANGED" * 20),
        ])
        self.write_mod("0002_-_ACVI_Only_In_14.data", payload)
        result = self.syncer.sync(self.mods)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.action, "applied")
        self.assertEqual(result.refused, [])
        cont = self.entry_container(self.file_14, 2)
        self.assertIn(b"CHANGED", cont.get(444).body)
        self.assertEqual(self.file_12.read_bytes(), self.bytes_12)
        self.assertNotIn("by content", self.log_text())


def build_extra_fixture_forge(path: Path):
    """A forge with six entries, so entry 4 is a container
    entry no other fixture forge has a number for."""
    cont = container_bytes([
        make_resource(3131, "ExtraFirst", b"extra" * 20),
        make_resource(3232, "ExtraSecond", b"more" * 20),
    ])
    filler = container_bytes([
        make_resource(4141, "Filler", b"fill" * 20),
    ])
    entries = [
        (16, "GlobalMetaFile", b"\x01\x02\x03\x04" * 8),
        (68321707701, "ACVI_Extra_A", Forge.build_payload(filler)),
        (68321707702, "ACVI_Extra_B", Forge.build_payload(filler)),
        (68321707703, "ACVI_Extra_C", Forge.build_payload(filler)),
        (68321707704, "ACVI_Extra_Only", Forge.build_payload(cont)),
        (17, "PrefetchingFileInfos", b"PREFETCH" * 100),
    ]
    write_forge_file(path, entries)


def extra_mod_payload(changes):
    resources = []
    for fid, name, data in ((3131, "ExtraFirst", b"extra" * 20),
                            (3232, "ExtraSecond", b"more" * 20)):
        resources.append(make_resource(fid, name,
                                       changes.get(fid, data)))
    return container_bytes(resources)


class UniqueBareNumberRoutingTests(unittest.TestCase):
    """A bare entry number that exists in exactly one forge
    routes to that forge and applies there."""

    EXTRA_REL = "dlc_99/DataPC_99_dlc.forge"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-bare-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        self.dlc_file = self.game / FORGE_REL
        self.dlc_file.parent.mkdir(parents=True)
        build_fixture_forge(self.dlc_file)
        self.extra_file = self.game / self.EXTRA_REL
        self.extra_file.parent.mkdir(parents=True)
        build_extra_fixture_forge(self.extra_file)
        self.dlc_original = self.dlc_file.read_bytes()
        self.mods = self.tmp / "mods"
        self.mods.mkdir()
        self.syncer = MultiForgeSync(self.game,
                                     data_dir=self.tmp / "data")

    def test_bare_number_unique_to_one_forge_applies_there(self):
        (self.mods / "0004.data").write_bytes(
            extra_mod_payload({3131: b"CHANGED" * 20}))
        result = self.syncer.sync(self.mods)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.action, "applied")
        self.assertEqual(result.refused, [])
        fg = Forge.open(self.extra_file)
        container = DataContainer.parse(
            fg.extract_entry(fg.entries[4]))
        self.assertIn(b"CHANGED", container.get(3131).body)
        self.assertEqual(self.dlc_file.read_bytes(),
                         self.dlc_original)


class ParsePayloadNameTests(unittest.TestCase):
    """The payload file name grammar, pinned shape by shape."""

    def test_name_shapes(self):
        cases = [
            # the numbered community name gives both parts
            ("2185_-_ACVI_CHR_P_JacobFrye.data",
             (2185, "ACVI_CHR_P_JacobFrye")),
            # the entry name itself may contain the separator;
            # only the first one splits number from name
            ("0001_-_ACVI_-_Test.data", (1, "ACVI_-_Test")),
            # an uppercase suffix still counts as a payload
            ("0001_-_ACVI_Test_A.DATA", (1, "ACVI_Test_A")),
            # a bare number with no suffix at all
            ("2185", (2185, None)),
            # leading zeros are just the number written out
            ("0007_-_NoSuchThing.data", (7, "NoSuchThing")),
            ("0042.data", (42, None)),
            # digits and the separator but no name after it:
            # the numbered pattern needs a name, so the whole
            # stem falls back to being treated as a name
            ("0001_-_.data", (None, "0001_-_")),
            # a file that is not a payload at all is read as a
            # bare entry name
            ("readme.txt", (None, "readme")),
            # a plain entry name with the payload suffix
            ("ACVI_Test_A.data", (None, "ACVI_Test_A")),
        ]
        for filename, expected in cases:
            with self.subTest(filename=filename):
                self.assertEqual(parse_payload_name(filename),
                                 expected)


class ResolveEntryTests(unittest.TestCase):
    """Handler._resolve_entry refusals, seen through apply."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-resolve-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        self.forge_file = self.game / FORGE_REL
        self.forge_file.parent.mkdir(parents=True)
        build_fixture_forge(self.forge_file)
        self.original_bytes = self.forge_file.read_bytes()
        self.mods = self.tmp / "mods"
        self.mods.mkdir()
        self.handler = Handler(self.game, FORGE_REL,
                               data_dir=self.tmp / "data")

    def write_mod(self, name, data):
        p = self.mods / name
        p.write_bytes(data)
        return p

    def test_number_with_a_disagreeing_name_is_refused(self):
        mod = self.write_mod("0001_-_NotTheName.data",
                             mod_payload({111: b"X" * 50}))
        result = self.handler.apply([mod])
        self.assertFalse(result.ok)
        self.assertIn("does not match entry 1", result.message)
        self.assertIn("ACVI_Test_A", result.message)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)

    def test_name_matching_two_entries_in_one_forge_is_refused(self):
        dup_file = self.game / "dlc_98/DataPC_98_dlc.forge"
        dup_file.parent.mkdir(parents=True)
        cont_a = container_bytes([
            make_resource(111, "First", b"alpha" * 20)])
        cont_b = container_bytes([
            make_resource(555, "Other", b"gamma" * 20)])
        write_forge_file(dup_file, [
            (16, "GlobalMetaFile", b"\x01\x02\x03\x04" * 8),
            (68321707594, "ACVI_Dup", Forge.build_payload(cont_a)),
            (68321707595, "ACVI_Dup", Forge.build_payload(cont_b)),
            (17, "PrefetchingFileInfos", b"PREFETCH" * 100),
        ])
        dup_original = dup_file.read_bytes()
        handler = Handler(self.game, "dlc_98/DataPC_98_dlc.forge",
                          data_dir=self.tmp / "data98")
        mod = self.write_mod("ACVI_Dup.data",
                             mod_payload({111: b"X" * 50}))
        result = handler.apply([mod])
        self.assertFalse(result.ok)
        self.assertIn("matches more than one entry",
                      result.message)
        self.assertEqual(dup_file.read_bytes(), dup_original)


class ExpandSourcesTests(unittest.TestCase):
    """expand_sources: argument order is load order, folders
    contribute their payloads in name order, and nothing is
    picked up from subfolders."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-expand-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_mixed_file_and_folder_arguments_keep_load_order(self):
        folder = self.tmp / "folder"
        folder.mkdir()
        (folder / "b_mod.data").write_bytes(b"b")
        (folder / "a_mod.data").write_bytes(b"a")
        first = self.tmp / "first.data"
        first.write_bytes(b"1")
        last = self.tmp / "last.data"
        last.write_bytes(b"2")
        result = expand_sources([first, folder, last])
        self.assertEqual([p.name for p in result],
                         ["first.data", "a_mod.data", "b_mod.data",
                          "last.data"])

    def test_uppercase_suffix_payloads_are_included(self):
        folder = self.tmp / "folder"
        folder.mkdir()
        (folder / "UPPER.DATA").write_bytes(b"u")
        (folder / "lower.data").write_bytes(b"l")
        (folder / "notes.txt").write_bytes(b"n")
        result = expand_sources([folder])
        self.assertEqual([p.name for p in result],
                         ["UPPER.DATA", "lower.data"])

    def test_payloads_in_subfolders_are_not_picked_up(self):
        folder = self.tmp / "folder"
        sub = folder / "sub"
        sub.mkdir(parents=True)
        (folder / "top.data").write_bytes(b"t")
        (sub / "nested.data").write_bytes(b"n")
        result = expand_sources([folder])
        self.assertEqual([p.name for p in result], ["top.data"])

    def test_a_missing_path_raises_handler_error(self):
        with self.assertRaises(HandlerError):
            expand_sources([self.tmp / "no-such-mod.data"])
        with self.assertRaises(HandlerError):
            expand_sources([self.tmp / "no-such-folder"])


class JournalRecoveryTests(unittest.TestCase):
    """The _recover branches the interrupted-apply test does
    not reach: each interrupted state, settled each way."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-recover-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        self.forge_file = self.game / FORGE_REL
        self.forge_file.parent.mkdir(parents=True)
        build_fixture_forge(self.forge_file)
        self.original_bytes = self.forge_file.read_bytes()
        self.mods = self.tmp / "mods"
        self.mods.mkdir()
        self.handler = Handler(self.game, FORGE_REL,
                               data_dir=self.tmp / "data")

    def apply_mod(self):
        mod = self.mods / "0001_-_ACVI_Test_A.data"
        mod.write_bytes(mod_payload({111: b"CHANGED" * 20}))
        result = self.handler.apply([mod])
        self.assertTrue(result.ok, result.message)
        return sha256_file(self.forge_file)

    def plant_journal(self, state, pending):
        journal = self.handler._read_journal()
        journal["state"] = state
        journal["pending_sha256"] = pending
        self.handler._write_journal(journal)
        return journal

    def test_applying_with_the_pending_build_in_place_settles(self):
        built_hash = self.apply_mod()
        self.plant_journal("applying", built_hash)
        journal = self.handler._recover(self.handler._read_journal())
        self.assertEqual(journal["state"], "applied")
        self.assertEqual(journal["applied_sha256"], built_hash)
        self.assertIsNone(journal["pending_sha256"])
        self.assertEqual(self.handler._read_journal()["state"],
                         "applied")

    def test_restoring_with_vanilla_in_place_settles_to_idle(self):
        self.apply_mod()
        vanilla = self.handler._read_journal()["vanilla_sha256"]
        self.plant_journal("restoring", vanilla)
        self.forge_file.write_bytes(self.original_bytes)
        journal = self.handler._recover(self.handler._read_journal())
        self.assertEqual(journal["state"], "idle")
        self.assertIsNone(journal["applied_sha256"])
        self.assertEqual(journal["mods"], [])

    def test_restoring_with_unknown_bytes_refuses(self):
        # The crash-then-update case: a run stopped mid swap,
        # and while it was stopped something else changed the
        # game file. Recovery must not put the old backup over
        # bytes it does not know; it refuses, the file is left
        # exactly as it was, and the journal stays mid swap
        # for the user to sort out. (A file that is missing
        # entirely is still put back from the backup; see
        # test_missing_forge_file_recovers_from_the_backup.)
        self.apply_mod()
        vanilla = self.handler._read_journal()["vanilla_sha256"]
        self.plant_journal("restoring", vanilla)
        self.forge_file.write_bytes(b"unknown bytes" * 100)
        with self.assertRaises(HandlerError):
            self.handler._recover(self.handler._read_journal())
        self.assertEqual(self.forge_file.read_bytes(),
                         b"unknown bytes" * 100)
        self.assertEqual(self.handler._read_journal()["state"],
                         "restoring")

    def test_missing_forge_file_recovers_from_the_backup(self):
        self.apply_mod()
        self.plant_journal("applying", "0" * 64)
        self.forge_file.unlink()
        journal = self.handler._recover(self.handler._read_journal())
        self.assertEqual(journal["state"], "idle")
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)

    def test_missing_forge_and_damaged_backup_fails_cleanly(self):
        self.apply_mod()
        self.plant_journal("applying", "0" * 64)
        backup = self.handler.backup_path
        data = bytearray(backup.read_bytes())
        data[5000] ^= 0xFF
        backup.write_bytes(bytes(data))
        self.forge_file.unlink()
        with self.assertRaises(HandlerError):
            self.handler._recover(self.handler._read_journal())
        self.assertFalse(self.forge_file.exists())

    def test_ensure_backup_rewrites_a_missing_backup(self):
        self.apply_mod()
        self.assertTrue(self.handler.restore().ok)
        journal = self.handler._read_journal()
        self.handler.backup_path.unlink()
        self.assertFalse(self.handler.backup_path.exists())
        self.handler._ensure_backup(journal)
        self.assertTrue(self.handler.backup_path.exists())
        self.assertEqual(sha256_file(self.handler.backup_path),
                         journal["vanilla_sha256"])
        self.assertEqual(self.handler.backup_path.read_bytes(),
                         self.original_bytes)


class DamagedJournalTests(unittest.TestCase):
    """A journal that cannot be read is reported plainly and
    nothing is changed on the strength of it."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-damaged-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        self.forge_file = self.game / FORGE_REL
        self.forge_file.parent.mkdir(parents=True)
        build_fixture_forge(self.forge_file)
        self.original_bytes = self.forge_file.read_bytes()
        self.mods = self.tmp / "mods"
        self.mods.mkdir()
        self.handler = Handler(self.game, FORGE_REL,
                               data_dir=self.tmp / "data")

    def damage_the_journal(self):
        self.handler.data_dir.mkdir(parents=True, exist_ok=True)
        self.handler.journal_path.write_bytes(b"\x00 not json {")

    def write_mod(self):
        p = self.mods / "0001_-_ACVI_Test_A.data"
        p.write_bytes(mod_payload({111: b"CHANGED" * 20}))
        return p

    def test_apply_reports_the_damage_and_changes_nothing(self):
        self.damage_the_journal()
        result = self.handler.apply([self.write_mod()])
        self.assertFalse(result.ok)
        self.assertIn("journal", result.message)
        self.assertIn("damaged", result.message)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)

    def test_restore_reports_the_damage_and_changes_nothing(self):
        self.damage_the_journal()
        result = self.handler.restore()
        self.assertFalse(result.ok)
        self.assertIn("damaged", result.message)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)

    def test_status_reports_the_damage(self):
        self.damage_the_journal()
        lines = "\n".join(self.handler.status())
        self.assertIn("journal", lines)
        self.assertIn("damaged", lines)

    def test_multi_sync_with_a_damaged_journal_is_not_a_success(self):
        # Both forges get a build in place, then one forge's
        # journal is damaged. Emptying the mods folder must
        # not report success as if every forge were vanilla:
        # the damaged forge cannot be accounted for, its build
        # stays in place, and the sync counts as failed, while
        # the healthy forge is still restored.
        root_file = self.game / ROOT_REL
        build_root_fixture_forge(root_file)
        root_original = root_file.read_bytes()
        data = self.tmp / "multidata"
        syncer = MultiForgeSync(self.game, data_dir=data)
        dlc_mod = self.mods / "0001_-_ACVI_Test_A.data"
        dlc_mod.write_bytes(mod_payload({111: b"CHANGED" * 20}))
        root_mod = self.mods / "0001_-_ACVI_Root_A.data"
        root_mod.write_bytes(root_mod_payload({777: b"ROOTED" * 20}))
        applied = syncer.sync(self.mods)
        self.assertTrue(applied.ok, applied.message)
        self.assertNotEqual(root_file.read_bytes(), root_original)
        (data / "journal-datapc.forge.json").write_bytes(
            b"\x00 not json {")
        dlc_mod.unlink()
        root_mod.unlink()
        result = syncer.sync(self.mods)
        self.assertFalse(result.ok, result.message)
        self.assertIn("damaged", result.message)
        # the healthy forge was restored; the damaged forge's
        # build is still in place, exactly why the sync may
        # not call itself a success
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)
        self.assertNotEqual(root_file.read_bytes(), root_original)


class WrongShapeJournalTests(unittest.TestCase):
    """A journal that parses but is not a proper record (a
    list, a string, a number, a record naming no forge, a
    record with no state) is damaged, exactly like one that
    does not parse at all. Before the fix, the multi-forge
    layer only counted unparseable files as damaged, and a
    wrong-shape journal crashed the sync with a raw
    AttributeError that blocked every forge."""

    SHAPES = [
        b"[1, 2, 3]",
        b'"just a string"',
        b"42",
        b'{"state": "applied"}',
        b'{"forge": "dlc_14/DataPC_14_dlc.forge"}',
    ]

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-shape-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        self.forge_file = self.game / FORGE_REL
        self.forge_file.parent.mkdir(parents=True)
        build_fixture_forge(self.forge_file)
        self.original_bytes = self.forge_file.read_bytes()
        self.mods = self.tmp / "mods"
        self.mods.mkdir()
        self.data = self.tmp / "data"
        self.data.mkdir()
        self.syncer = MultiForgeSync(self.game, data_dir=self.data)

    def test_every_wrong_shape_counts_as_damaged(self):
        journal_path = self.data / "journal.json"
        for shape in self.SHAPES:
            with self.subTest(shape=shape):
                journal_path.write_bytes(shape)
                damaged = self.syncer._damaged_journals()
                self.assertEqual([name for name, _why in damaged],
                                 ["journal.json"])
                self.assertEqual(self.syncer._journaled_forges(),
                                 {})

    def test_wrong_shape_journal_fails_the_sync_plainly(self):
        (self.data / "journal.json").write_bytes(b"[1, 2, 3]")
        result = self.syncer.sync(self.mods)
        self.assertFalse(result.ok, result.message)
        self.assertIn("damaged", result.message)
        self.assertNotIn("AttributeError", result.message)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)

    def test_wrong_shape_journal_fails_the_restore_plainly(self):
        (self.data / "journal.json").write_bytes(b"[1, 2, 3]")
        result = self.syncer.restore()
        self.assertFalse(result.ok, result.message)
        self.assertIn("damaged", result.message)
        self.assertNotIn("AttributeError", result.message)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)

    def test_handler_apply_and_restore_refuse_a_list_journal(self):
        # At the Handler level a journal holding a list is
        # truthy, so it reaches the field lookups; apply and
        # restore must still come back as plain failures with
        # the forge untouched, never as a crash out of the
        # command.
        handler = Handler(self.game, FORGE_REL, data_dir=self.data)
        handler.journal_path.write_bytes(b"[1, 2, 3]")
        mod = self.mods / "0001_-_ACVI_Test_A.data"
        mod.write_bytes(mod_payload({111: b"CHANGED" * 20}))
        applied = handler.apply([mod])
        self.assertFalse(applied.ok)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)
        restored = handler.restore()
        self.assertFalse(restored.ok)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)


class WholeRunLockTests(unittest.TestCase):
    """One run lock covers a whole multi-forge sync or
    restore. Before the fix, the lock was taken and released
    per forge inside each Handler call, so between forges a
    second run could start and interleave with the first."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-lock-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        self.forge_file = self.game / FORGE_REL
        self.forge_file.parent.mkdir(parents=True)
        build_fixture_forge(self.forge_file)
        self.root_file = self.game / ROOT_REL
        build_root_fixture_forge(self.root_file)
        self.mods = self.tmp / "mods"
        self.mods.mkdir()
        self.data = self.tmp / "data"
        self.syncer = MultiForgeSync(self.game, data_dir=self.data)

    def test_a_second_sync_starting_mid_run_fails_plainly(self):
        (self.mods / "0001_-_ACVI_Test_A.data").write_bytes(
            mod_payload({111: b"CHANGED" * 20}))
        (self.mods / "0001_-_ACVI_Root_A.data").write_bytes(
            root_mod_payload({777: b"ROOTED" * 20}))
        nested = {}
        original = MultiForgeSync._build_index

        def wrapper(syncer, relpaths):
            if "result" not in nested:
                # The first run is inside its sync here, past
                # the point where it took the run lock. A
                # second sync starting now must fail plainly
                # rather than slip in between forges.
                nested["result"] = MultiForgeSync(
                    self.game, data_dir=self.data).sync(self.mods)
            return original(syncer, relpaths)

        with mock.patch.object(MultiForgeSync, "_build_index",
                               wrapper):
            result = self.syncer.sync(self.mods)
        self.assertTrue(result.ok, result.message)
        self.assertIn("result", nested)
        self.assertFalse(nested["result"].ok)
        self.assertIn("another ForgeHand run is in progress",
                      nested["result"].message)

    def test_a_held_lock_blocks_sync_and_restore(self):
        lock = RunLock(self.data)
        lock.acquire()
        try:
            synced = self.syncer.sync(self.mods)
            self.assertFalse(synced.ok)
            self.assertIn("another ForgeHand run is in progress",
                          synced.message)
            restored = self.syncer.restore()
            self.assertFalse(restored.ok)
            self.assertIn("another ForgeHand run is in progress",
                          restored.message)
        finally:
            lock.release()


class MissingJournaledForgeTests(unittest.TestCase):
    """A forge named in a journal but gone from the game
    folder fails the sync. Before the fix it was only logged
    while the sync, and so the launch, reported success on a
    state nobody could account for."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-gone-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        self.forge_file = self.game / FORGE_REL
        self.forge_file.parent.mkdir(parents=True)
        build_fixture_forge(self.forge_file)
        self.mods = self.tmp / "mods"
        self.mods.mkdir()
        self.data = self.tmp / "data"
        self.syncer = MultiForgeSync(self.game, data_dir=self.data)

    def test_a_missing_journaled_forge_fails_the_sync(self):
        mod = self.mods / "0001_-_ACVI_Test_A.data"
        mod.write_bytes(mod_payload({111: b"CHANGED" * 20}))
        applied = self.syncer.sync(self.mods)
        self.assertTrue(applied.ok, applied.message)
        self.forge_file.unlink()
        mod.unlink()
        result = self.syncer.sync(self.mods)
        self.assertFalse(result.ok, result.message)
        self.assertIn(FORGE_REL, result.message)
        self.assertIn("not in the game folder", result.message)


class DuplicateDiscoveryTests(unittest.TestCase):
    """Byte-identical copies of a forge inside the game
    folder count as the one forge at its canonical location.
    Before the fix, a backup copy of a forge kept anywhere in
    the game folder made every payload for that forge
    ambiguous and stopped all modding."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-dupe-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        self.forge_file = self.game / FORGE_REL
        self.forge_file.parent.mkdir(parents=True)
        build_fixture_forge(self.forge_file)
        self.original_bytes = self.forge_file.read_bytes()
        self.mods = self.tmp / "mods"
        self.mods.mkdir()
        self.data = self.tmp / "data"
        self.syncer = MultiForgeSync(self.game, data_dir=self.data)

    def test_a_backup_copy_does_not_block_routing(self):
        root_copy = self.game / "DataPC_14_dlc - Copy.forge"
        root_copy.write_bytes(self.original_bytes)
        backup_dir = self.game / "backup"
        backup_dir.mkdir()
        backup_copy = backup_dir / "DataPC_14_dlc.forge"
        backup_copy.write_bytes(self.original_bytes)
        (self.mods / "0001_-_ACVI_Test_A.data").write_bytes(
            mod_payload({111: b"CHANGED" * 20}))
        result = self.syncer.sync(self.mods)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.refused, [])
        # the payload went to the forge in its dlc folder;
        # both copies are untouched
        self.assertNotEqual(self.forge_file.read_bytes(),
                            self.original_bytes)
        self.assertEqual(root_copy.read_bytes(),
                         self.original_bytes)
        self.assertEqual(backup_copy.read_bytes(),
                         self.original_bytes)
        log = (self.data / "forgehand.log").read_text(
            encoding="utf-8")
        self.assertIn("byte for byte copy", log)


class CliRecordTests(unittest.TestCase):
    """The setup record fills in only what the command line
    left out. A restore named with --game alone never needed
    the record, so a damaged record must not block it; with
    no --game the record is the only source of the game
    folder, and a damaged one still blocks."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-cli-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        forge_file = self.game / FORGE_REL
        forge_file.parent.mkdir(parents=True)
        build_fixture_forge(forge_file)

    def damaged_record(self):
        from forgehand import firstrun

        def boom(_program_dir):
            raise firstrun.SetupError(
                "the setup record is damaged")

        return firstrun, boom

    def test_restore_with_game_only_survives_a_damaged_record(self):
        from forgehand.cli import main
        firstrun, boom = self.damaged_record()
        with mock.patch.object(firstrun, "read_config", boom):
            rc = main(["--game", str(self.game), "restore"])
        self.assertEqual(rc, 0)

    def test_restore_without_game_is_blocked_by_a_damaged_record(self):
        from forgehand.cli import main
        firstrun, boom = self.damaged_record()
        with mock.patch.object(firstrun, "read_config", boom):
            rc = main(["restore"])
        self.assertEqual(rc, 1)


class GuardStateAssertionTests(unittest.TestCase):
    """The state halves of two guard tests that used to
    assert only the failure and its message: the forge bytes
    after the failed run are the real contract."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-state-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        self.forge_file = self.game / FORGE_REL
        self.forge_file.parent.mkdir(parents=True)
        build_fixture_forge(self.forge_file)
        self.original_bytes = self.forge_file.read_bytes()
        self.mods = self.tmp / "mods"
        self.mods.mkdir()
        self.data = self.tmp / "data"

    def test_noop_sync_with_a_damaged_backup_changes_nothing(self):
        handler = Handler(self.game, FORGE_REL, data_dir=self.data)
        (self.mods / "0001_-_ACVI_Test_A.data").write_bytes(
            mod_payload({111: b"CHANGED" * 20}))
        applied = handler.sync(self.mods)
        self.assertTrue(applied.ok, applied.message)
        built = self.forge_file.read_bytes()
        self.assertNotEqual(built, self.original_bytes)
        handler.backup_path.write_bytes(b"damaged backup")
        result = handler.sync(self.mods)
        self.assertFalse(result.ok, result.message)
        self.assertIn("backup", result.message)
        # the failure is the whole story: the built forge in
        # the game folder is byte for byte what it was
        self.assertEqual(self.forge_file.read_bytes(), built)

    def test_restore_all_with_a_damaged_journal_leaves_it_alone(self):
        root_file = self.game / ROOT_REL
        build_root_fixture_forge(root_file)
        root_original = root_file.read_bytes()
        syncer = MultiForgeSync(self.game, data_dir=self.data)
        (self.mods / "0001_-_ACVI_Test_A.data").write_bytes(
            mod_payload({111: b"CHANGED" * 20}))
        (self.mods / "0001_-_ACVI_Root_A.data").write_bytes(
            root_mod_payload({777: b"ROOTED" * 20}))
        applied = syncer.sync(self.mods)
        self.assertTrue(applied.ok, applied.message)
        root_built = root_file.read_bytes()
        self.assertNotEqual(root_built, root_original)
        (self.data / "journal-datapc.forge.json").write_bytes(
            b"\x00 not json {")
        result = syncer.restore()
        self.assertFalse(result.ok, result.message)
        self.assertIn("damaged", result.message)
        # the healthy forge went back to vanilla; the damaged
        # forge's file is exactly the build that was in place,
        # untouched by the restore it could not account for
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)
        self.assertEqual(root_file.read_bytes(), root_built)


if __name__ == "__main__":
    unittest.main()
