"""Regression tests for the core safety guards.

Each class pins one guard the audit added to the handler, the
multi-forge sync and the CLI:

- apply, restore and sync refuse when the game file matches
  neither the recorded vanilla forge nor the build ForgeHand
  put in place, instead of writing over an outside change
- the cleanup record keeps a forge whose journal is damaged,
  and record or journal damage is logged, not silent
- a damaged journal makes a multi-forge sync fail, not skip
- a no-op sync checks the vanilla backup is still there and
  still good
- runs take turns through the data folder lock file
- the sync paths create the mods folder when it is missing
- the restore command restores every journaled forge, not
  just the default one

The fixtures are the synthetic forges from test_forgehand.
Everything runs in temporary folders.
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from forgehand.cli import main as cli_main
from forgehand.handler import (LOCK_NAME, LOCK_STALE_SECONDS,
                               Handler, HandlerError, RunLock,
                               _fsync, read_cleanup_record,
                               sha256_file, write_cleanup_record)
from forgehand.multiforge import MultiForgeSync
from test_forgehand import (build_fixture_forge,
                            build_root_fixture_forge, mod_payload,
                            root_mod_payload)

FORGE_REL = "dlc_14/DataPC_14_dlc.forge"
ROOT_REL = "DataPC.forge"
MOD_NAME = "0001_-_ACVI_Test_A.data"
ROOT_MOD_NAME = "0001_-_ACVI_Root_A.data"


class GuardCase(unittest.TestCase):
    """One fixture forge, one handler."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-guard-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.game = self.tmp / "game"
        self.forge_file = self.game / FORGE_REL
        self.forge_file.parent.mkdir(parents=True)
        build_fixture_forge(self.forge_file)
        self.original_bytes = self.forge_file.read_bytes()
        self.mods = self.tmp / "mods"
        self.mods.mkdir()
        self.data = self.tmp / "data"
        self.handler = Handler(self.game, FORGE_REL,
                               data_dir=self.data)

    def write_mod(self, name, data, folder=None):
        p = (folder or self.mods) / name
        p.write_bytes(data)
        return p

    def apply_one_mod(self):
        mod = self.write_mod(MOD_NAME,
                             mod_payload({111: b"CHANGED" * 20}))
        result = self.handler.apply([mod])
        self.assertTrue(result.ok, result.message)
        return mod

    def tamper_forge(self):
        """Change the game file the way an outside update or
        repair would: bytes ForgeHand has never seen."""
        data = bytearray(self.forge_file.read_bytes())
        data[len(data) // 2] ^= 0xFF
        self.forge_file.write_bytes(bytes(data))
        return bytes(data)

    def log_text(self):
        path = self.data / "forgehand.log"
        return path.read_text(encoding="utf-8") \
            if path.exists() else ""


class UnknownBytesTests(GuardCase):
    """The game file has to hold the recorded vanilla forge or
    a ForgeHand build. Anything else stops the run."""

    def test_apply_refuses_after_an_outside_change(self):
        self.apply_one_mod()
        tampered = self.tamper_forge()
        other = self.write_mod("0001.data",
                               mod_payload({222: b"OTHER" * 24}))
        result = self.handler.apply([other])
        self.assertFalse(result.ok)
        self.assertIn("matches neither", result.message)
        self.assertIn("changed by something else",
                      result.message)
        self.assertEqual(self.forge_file.read_bytes(), tampered)

    def test_restore_refuses_after_an_outside_change(self):
        self.apply_one_mod()
        tampered = self.tamper_forge()
        result = self.handler.restore()
        self.assertFalse(result.ok)
        self.assertIn("matches neither", result.message)
        self.assertEqual(self.forge_file.read_bytes(), tampered)

    def test_sync_refuses_after_an_outside_change(self):
        self.write_mod(MOD_NAME,
                       mod_payload({111: b"CHANGED" * 20}))
        self.assertEqual(self.handler.sync(self.mods).action,
                         "applied")
        tampered = self.tamper_forge()
        self.write_mod(MOD_NAME,
                       mod_payload({111: b"AGAIN" * 24}))
        result = self.handler.sync(self.mods)
        self.assertFalse(result.ok, result.message)
        self.assertEqual(self.forge_file.read_bytes(), tampered)

    def test_status_warns_about_the_unknown_file(self):
        self.apply_one_mod()
        self.tamper_forge()
        lines = "\n".join(self.handler.status())
        self.assertIn("matches neither", lines)

    def test_known_states_still_work(self):
        # vanilla, then a build, then a rebuild over the build,
        # then vanilla again: none of these are unknown bytes
        self.apply_one_mod()
        again = self.write_mod("0001.data",
                               mod_payload({222: b"OTHER" * 24}))
        result = self.handler.apply([again])
        self.assertTrue(result.ok, result.message)
        back = self.handler.restore()
        self.assertTrue(back.ok, back.message)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)
        once_more = self.handler.apply([again])
        self.assertTrue(once_more.ok, once_more.message)

    def test_an_interrupted_run_still_recovers(self):
        # Recovery is the carve-out: a run that stopped mid swap
        # is settled first, and only then does the guard judge
        # what is on disk.
        self.apply_one_mod()
        journal = self.handler._read_journal()
        journal["state"] = "applying"
        journal["pending_sha256"] = "0" * 64
        self.handler._write_journal(journal)
        result = self.handler.restore()
        self.assertTrue(result.ok, result.message)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)


class CrashThenUpdateTests(GuardCase):
    """A run that stopped mid swap, followed by an outside
    change to the game file. Recovery used to put the old
    backup over whatever it found, which silently undid a
    game update that landed while the run was stopped. Now
    recovery refuses, like the guard, and changes nothing."""

    def plant_mid_swap(self, state):
        journal = self.handler._read_journal()
        journal["state"] = state
        journal["pending_sha256"] = "0" * 64
        self.handler._write_journal(journal)

    def test_apply_refuses_after_a_crash_then_an_update(self):
        self.apply_one_mod()
        self.plant_mid_swap("applying")
        updated = self.tamper_forge()
        other = self.write_mod("0001.data",
                               mod_payload({222: b"OTHER" * 24}))
        result = self.handler.apply([other])
        self.assertFalse(result.ok)
        self.assertIn("matches neither", result.message)
        self.assertEqual(self.forge_file.read_bytes(), updated)
        # the journal stays mid swap for the user to sort out
        self.assertEqual(self.handler._read_journal()["state"],
                         "applying")

    def test_restore_refuses_after_a_crash_then_an_update(self):
        self.apply_one_mod()
        self.plant_mid_swap("restoring")
        updated = self.tamper_forge()
        result = self.handler.restore()
        self.assertFalse(result.ok)
        self.assertIn("matches neither", result.message)
        self.assertEqual(self.forge_file.read_bytes(), updated)
        self.assertEqual(self.handler._read_journal()["state"],
                         "restoring")

    def test_a_missing_file_mid_swap_still_recovers(self):
        # Only an existing file with unknown bytes is refused;
        # a file that is gone entirely is still put back from
        # the verified backup.
        self.apply_one_mod()
        self.plant_mid_swap("applying")
        self.forge_file.unlink()
        result = self.handler.restore()
        self.assertTrue(result.ok, result.message)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)


class CleanupRecordGuardTests(GuardCase):
    """The cleanup record must never lose a forge, and damage
    to it or to a journal is said out loud in the log."""

    def test_a_damaged_journal_keeps_its_forge_in_the_record(self):
        self.apply_one_mod()
        record = read_cleanup_record(self.data)
        self.assertEqual(len(record["forges"]), 1)
        entry = record["forges"][0]
        self.handler.journal_path.write_bytes(b"not json {")
        self.handler._refresh_cleanup_record()
        record = read_cleanup_record(self.data)
        self.assertIsNotNone(record)
        self.assertEqual(len(record["forges"]), 1)
        kept = record["forges"][0]
        self.assertEqual(kept["forge"], entry["forge"])
        self.assertEqual(kept["vanilla_sha256"],
                         entry["vanilla_sha256"])
        self.assertEqual(kept["backup"], entry["backup"])
        self.assertIn("journal file journal.json is damaged",
                      self.log_text())

    def test_a_damaged_cleanup_record_is_logged_and_rebuilt(self):
        self.apply_one_mod()
        (self.data / "cleanup.json").write_bytes(b"garbage {")
        self.handler._refresh_cleanup_record()
        record = read_cleanup_record(self.data)
        self.assertIsNotNone(record)
        self.assertEqual(len(record["forges"]), 1)
        self.assertIn("the cleanup record is damaged",
                      self.log_text())

    def test_a_carried_entry_with_a_bad_hash_is_dropped(self):
        # An entry carried forward from the previous record
        # is validated like a rebuilt one: a bad hash shape
        # would make the DLL fail the whole record, so the
        # refresh drops the entry and logs the forge's name
        # instead of emitting it again.
        self.apply_one_mod()
        record = read_cleanup_record(self.data)
        record["forges"][0]["vanilla_sha256"] = "not-a-hash"
        write_cleanup_record(self.data, record)
        self.handler.journal_path.write_bytes(b"not json {")
        self.handler._refresh_cleanup_record()
        record = read_cleanup_record(self.data)
        self.assertIsNotNone(record)
        self.assertEqual(record["forges"], [])
        self.assertIn("cleanup record entry for",
                      self.log_text())
        self.assertIn("was dropped", self.log_text())

    def test_a_journal_with_a_bad_hash_writes_no_entry(self):
        # A journal whose vanilla hash is not 64 hex
        # characters (a damaged or hand edited journal)
        # produces no record entry from that journal: the
        # entry built from it is the shape the DLL would
        # reject whole, so it is dropped with a log line
        # naming the forge, and the bad value never reaches
        # the record. The entry the record already held for
        # the forge (built when the journal was good, and
        # itself validated) is what stays.
        self.apply_one_mod()
        good = read_cleanup_record(self.data)["forges"][0]
        journal = json.loads(
            self.handler.journal_path.read_text(
                encoding="utf-8"))
        journal["vanilla_sha256"] = "xyz"
        self.handler.journal_path.write_text(
            json.dumps(journal), encoding="utf-8")
        self.handler._refresh_cleanup_record()
        record = read_cleanup_record(self.data)
        self.assertIsNotNone(record)
        self.assertEqual(len(record["forges"]), 1)
        self.assertEqual(record["forges"][0]["vanilla_sha256"],
                         good["vanilla_sha256"])
        self.assertNotEqual(
            record["forges"][0]["vanilla_sha256"], "xyz")
        self.assertIn("no record entry was written",
                      self.log_text())
        self.assertTrue(self.handler.journal_path.exists())

    def test_a_future_lock_stamp_is_clamped_before_ageing(self):
        # A lock stamped far in the future (a clock set
        # forward during a run, a hand edited file) is
        # clamped to now before it is aged, the rule the
        # dxgi.dll applies too: it blocks like a fresh lock
        # taken now, and the blocked message's clearing time
        # is counted from now, not from the future stamp
        # (unclamped, it would name a time years away).
        self.data.mkdir(parents=True, exist_ok=True)
        lock_path = self.data / LOCK_NAME
        future = time.time() + 10 * 365 * 24 * 60 * 60
        lock_path.write_text(f"{future}\n", encoding="ascii",
                             newline="")
        lock = RunLock(self.data)
        with self.assertRaises(HandlerError) as caught:
            lock.acquire()
        message = str(caught.exception)
        self.assertIn("another ForgeHand run is in progress",
                      message)
        expected = {
            datetime.fromtimestamp(
                time.time() + LOCK_STALE_SECONDS + drift
            ).strftime("%H:%M")
            for drift in (0, 60, 120)}
        self.assertTrue(
            any(f"by about {t}" in message for t in expected),
            message)


class NoOpBackupTests(GuardCase):
    """A sync that changes nothing still has to know the
    vanilla backup is there and good."""

    def sync_one_mod(self):
        self.write_mod(MOD_NAME,
                       mod_payload({111: b"CHANGED" * 20}))
        result = self.handler.sync(self.mods)
        self.assertEqual(result.action, "applied")

    def test_noop_sync_fails_when_the_backup_is_missing(self):
        self.sync_one_mod()
        built = self.forge_file.read_bytes()
        self.handler.backup_path.unlink()
        result = self.handler.sync(self.mods)
        self.assertFalse(result.ok, result.message)
        self.assertIn("vanilla backup is missing",
                      result.message)
        self.assertEqual(self.forge_file.read_bytes(), built)

    def test_noop_sync_fails_when_the_backup_is_damaged(self):
        self.sync_one_mod()
        backup = self.handler.backup_path
        data = bytearray(backup.read_bytes())
        data[100] ^= 0xFF
        backup.write_bytes(bytes(data))
        result = self.handler.sync(self.mods)
        self.assertFalse(result.ok, result.message)
        self.assertIn("does not match its recorded hash",
                      result.message)

    def test_noop_sync_still_passes_with_a_good_backup(self):
        self.sync_one_mod()
        result = self.handler.sync(self.mods)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.action, "none")


class RunLockTests(GuardCase):
    """One run at a time per data folder, through the lock
    file. Status never takes the lock."""

    def plant_lock(self, age_seconds=0):
        self.data.mkdir(parents=True, exist_ok=True)
        lock = self.data / LOCK_NAME
        lock.write_text(f"{time.time() - age_seconds}\n",
                        encoding="ascii", newline="")
        return lock

    def test_a_fresh_lock_blocks_apply(self):
        lock = self.plant_lock()
        mod = self.write_mod(MOD_NAME,
                             mod_payload({111: b"CHANGED" * 20}))
        result = self.handler.apply([mod])
        self.assertFalse(result.ok)
        self.assertIn("another ForgeHand run is in progress",
                      result.message)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)
        # the other run's lock is left exactly as it was
        self.assertTrue(lock.exists())

    def test_a_fresh_lock_blocks_restore_and_sync(self):
        self.apply_one_mod()
        self.plant_lock()
        self.assertFalse(self.handler.restore().ok)
        result = self.handler.sync(self.mods)
        self.assertFalse(result.ok)
        self.assertIn("another ForgeHand run is in progress",
                      result.message)

    def test_a_stale_lock_is_taken_over(self):
        lock = self.plant_lock(age_seconds=2 * 60 * 60 + 60)
        mod = self.write_mod(MOD_NAME,
                             mod_payload({111: b"CHANGED" * 20}))
        result = self.handler.apply([mod])
        self.assertTrue(result.ok, result.message)
        self.assertFalse(lock.exists())

    def test_the_stale_window_is_pinned_by_fixed_ages(self):
        # The two ages here are plain seconds on purpose, not
        # derived from LOCK_STALE_SECONDS: the mutation check
        # found the window was pinned only by a constant
        # assertion, while the behavioural tests computed
        # their ages from the constant itself and adapted to
        # a regressed value. The window is twenty minutes
        # (four five-minute heartbeats). A lock stamped 25
        # minutes ago with no refresh since is a dead run and
        # is taken over; at the old two-hour window this lock
        # would still block, and this test would fail. A lock
        # stamped 10 minutes ago may belong to a live run
        # between heartbeats and still blocks.
        lock = self.plant_lock(age_seconds=25 * 60)
        mod = self.write_mod(MOD_NAME,
                             mod_payload({111: b"CHANGED" * 20}))
        result = self.handler.apply([mod])
        self.assertTrue(result.ok, result.message)
        self.assertFalse(lock.exists())
        self.plant_lock(age_seconds=10 * 60)
        result = self.handler.apply([mod])
        self.assertFalse(result.ok)
        self.assertIn("another ForgeHand run is in progress",
                      result.message)

    def test_the_lock_is_released_after_a_run(self):
        self.apply_one_mod()
        self.assertFalse((self.data / LOCK_NAME).exists())
        self.assertTrue(self.handler.restore().ok)
        self.assertFalse((self.data / LOCK_NAME).exists())

    def test_status_never_takes_the_lock(self):
        self.plant_lock()
        lines = self.handler.status()
        self.assertIn("game folder", lines[0])
        self.assertTrue((self.data / LOCK_NAME).exists())


class ModsFolderCreationTests(GuardCase):
    def test_handler_sync_creates_the_mods_folder(self):
        missing = self.tmp / "fresh-mods"
        result = self.handler.sync(missing)
        self.assertTrue(result.ok, result.message)
        self.assertTrue(missing.is_dir())

    def test_sync_with_the_mods_path_blocked_by_a_file(self):
        # The mkdir and the folder read sit inside the guard
        # now: a blocked path is a plain failure, not an
        # exception escaping the launch trigger.
        blocked = self.tmp / "blocked-mods"
        blocked.write_bytes(b"a file, not a folder")
        result = self.handler.sync(blocked)
        self.assertFalse(result.ok, result.message)


class RunLockRaceTests(GuardCase):
    """The round two lock: atomic creation, a heartbeat, a
    two hour staleness window, and sane behaviour around
    damaged lock files."""

    def test_concurrent_acquire_has_exactly_one_holder(self):
        self.data.mkdir(parents=True, exist_ok=True)
        barrier = threading.Barrier(8)
        held, blocked = [], []

        def worker():
            lock = RunLock(self.data)
            barrier.wait(timeout=10)
            try:
                lock.acquire()
            except HandlerError:
                blocked.append(lock)
            else:
                held.append(lock)

        threads = [threading.Thread(target=worker)
                   for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(len(held), 1)
        self.assertEqual(len(blocked), 7)
        held[0].release()
        self.assertFalse((self.data / LOCK_NAME).exists())

    def test_release_after_takeover_keeps_the_new_lock(self):
        first = RunLock(self.data)
        first.acquire()
        lock_path = self.data / LOCK_NAME
        old = time.time() - LOCK_STALE_SECONDS - 60
        lock_path.write_text(f"{old}\n", encoding="ascii",
                             newline="")
        second = RunLock(self.data)
        # Mint the takeover stamp one second ahead of the
        # real clock. A coarse clock (the Windows system
        # clock can tick in steps of several milliseconds)
        # can otherwise mint the takeover stamp inside the
        # same tick as the first lock's stamp, making the
        # two values identical, and the first lock's release
        # then cannot tell the lock changed hands. A real
        # takeover always replaces a stamp that is hours
        # old, so this only ever bites in a test; the offset
        # makes the two stamps differ by construction.
        real_time = time.time
        with mock.patch.object(time, "time",
                               lambda: real_time() + 1.0):
            second.acquire()
        first.release()
        # the file is the second run's lock, not the first's
        # to remove
        self.assertTrue(lock_path.exists())
        second.release()
        self.assertFalse(lock_path.exists())

    def test_the_blocked_message_says_the_block_clears(self):
        self.data.mkdir(parents=True, exist_ok=True)
        (self.data / LOCK_NAME).write_text(
            f"{time.time()}\n", encoding="ascii", newline="")
        mod = self.write_mod(MOD_NAME,
                             mod_payload({111: b"CHANGED" * 20}))
        result = self.handler.apply([mod])
        self.assertFalse(result.ok)
        self.assertIn("another ForgeHand run is in progress",
                      result.message)
        self.assertIn("clears on its own", result.message)

    def test_a_garbage_lock_with_a_fresh_mtime_blocks(self):
        self.data.mkdir(parents=True, exist_ok=True)
        (self.data / LOCK_NAME).write_bytes(b"not a timestamp")
        mod = self.write_mod(MOD_NAME,
                             mod_payload({111: b"CHANGED" * 20}))
        result = self.handler.apply([mod])
        self.assertFalse(result.ok)
        self.assertIn("another ForgeHand run is in progress",
                      result.message)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)

    def test_a_garbage_lock_with_an_old_mtime_is_taken_over(self):
        self.data.mkdir(parents=True, exist_ok=True)
        lock = self.data / LOCK_NAME
        lock.write_bytes(b"not a timestamp")
        old = time.time() - LOCK_STALE_SECONDS - 60
        os.utime(lock, (old, old))
        mod = self.write_mod(MOD_NAME,
                             mod_payload({111: b"CHANGED" * 20}))
        result = self.handler.apply([mod])
        self.assertTrue(result.ok, result.message)
        self.assertFalse(lock.exists())

    def test_an_empty_folder_at_the_lock_path_is_removed(self):
        (self.data / LOCK_NAME).mkdir(parents=True)
        mod = self.write_mod(MOD_NAME,
                             mod_payload({111: b"CHANGED" * 20}))
        result = self.handler.apply([mod])
        self.assertTrue(result.ok, result.message)

    def test_a_full_folder_at_the_lock_path_fails_plainly(self):
        folder = self.data / LOCK_NAME
        folder.mkdir(parents=True)
        (folder / "occupant").write_text("x")
        mod = self.write_mod(MOD_NAME,
                             mod_payload({111: b"CHANGED" * 20}))
        result = self.handler.apply([mod])
        self.assertFalse(result.ok)
        self.assertIn("a folder sits", result.message)

    def test_the_heartbeat_refreshes_the_stamp(self):
        lock = RunLock(self.data)
        with mock.patch("forgehand.handler."
                        "LOCK_HEARTBEAT_SECONDS", 0.05):
            lock.acquire()
            first_stamp = lock._stamp
            time.sleep(0.3)
            self.assertGreater(lock._stamp, first_stamp)
            lock.release()
        self.assertFalse((self.data / LOCK_NAME).exists())


class DurabilityTests(GuardCase):
    def test_fsync_accepts_files_folders_and_missing_paths(self):
        _fsync(self.forge_file)
        _fsync(self.game)
        _fsync(self.tmp / "not-there")


class FreeSpaceTests(GuardCase):
    """An apply that will rebuild checks the game drive can
    hold the work before anything moves."""

    def test_apply_refuses_when_the_drive_is_full(self):
        mod = self.write_mod(MOD_NAME,
                             mod_payload({111: b"CHANGED" * 20}))
        with mock.patch("forgehand.handler.shutil.disk_usage",
                        return_value=mock.Mock(free=0)):
            result = self.handler.apply([mod])
        self.assertFalse(result.ok)
        self.assertIn("not enough free space", result.message)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)

    def test_apply_goes_on_with_room_to_spare(self):
        mod = self.write_mod(MOD_NAME,
                             mod_payload({111: b"CHANGED" * 20}))
        with mock.patch("forgehand.handler.shutil.disk_usage",
                        return_value=mock.Mock(free=10 ** 15)):
            result = self.handler.apply([mod])
        self.assertTrue(result.ok, result.message)


class InstallRetryTests(GuardCase):
    """A brief sharing lock on a swap or a post-swap hash
    read is ridden out, not reported as a failure."""

    def test_install_retries_a_transient_sharing_lock(self):
        src = self.tmp / "src.bin"
        src.write_bytes(b"x" * 100)
        dst = self.tmp / "dst.bin"
        real_copy = shutil.copyfile
        calls = []

        def flaky(s, d):
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError("locked by a scanner")
            return real_copy(s, d)

        with mock.patch("forgehand.handler."
                        "INSTALL_RETRY_DELAYS", (0, 0, 0, 0)), \
                mock.patch("forgehand.handler.shutil.copyfile",
                           side_effect=flaky):
            self.handler._install_file(src, dst)
        self.assertEqual(dst.read_bytes(), b"x" * 100)
        self.assertEqual(len(calls), 3)

    def test_install_gives_up_after_the_retries(self):
        src = self.tmp / "src.bin"
        src.write_bytes(b"x" * 100)
        dst = self.tmp / "dst.bin"
        with mock.patch("forgehand.handler."
                        "INSTALL_RETRY_DELAYS", (0, 0)), \
                mock.patch("forgehand.handler.shutil.copyfile",
                           side_effect=PermissionError("locked")):
            with self.assertRaises(PermissionError):
                self.handler._install_file(src, dst)

    def test_the_post_swap_hash_read_retries(self):
        real_hash = sha256_file
        calls = []

        def flaky(path):
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError("locked by a scanner")
            return real_hash(path)

        with mock.patch("forgehand.handler."
                        "INSTALL_RETRY_DELAYS", (0, 0, 0, 0)), \
                mock.patch("forgehand.handler.sha256_file",
                           side_effect=flaky):
            digest = self.handler._hash_with_retry(self.forge_file)
        self.assertEqual(digest, real_hash(self.forge_file))
        self.assertEqual(len(calls), 3)


class SwapWindowTests(GuardCase):
    """The window between the unknown-bytes check and the
    swap: a store update or repair landing while a build is
    being made must never be overwritten by that build, and
    a swap is only claimed once its bytes are on disk."""

    def tamper_during(self, state):
        """Patch the journal write so the forge is replaced
        by outside bytes at the moment the run marks itself
        as swapping: after the check at the top of the run,
        before the swap itself."""
        real_write = self.handler._write_journal

        def spy(journal):
            real_write(journal)
            if journal.get("state") == state:
                self.forge_file.write_bytes(b"store update bytes")

        return mock.patch.object(self.handler, "_write_journal",
                                 spy)

    def test_apply_rechecks_right_before_the_swap(self):
        mod = self.write_mod(MOD_NAME,
                             mod_payload({111: b"CHANGED" * 20}))
        with self.tamper_during("applying"):
            result = self.handler.apply([mod])
        self.assertFalse(result.ok)
        self.assertIn("matches neither", result.message)
        # the outside bytes are still there: the build made
        # from the old backup was not put over them
        self.assertEqual(self.forge_file.read_bytes(),
                         b"store update bytes")

    def test_restore_rechecks_right_before_the_swap(self):
        self.apply_one_mod()
        with self.tamper_during("restoring"):
            result = self.handler.restore()
        self.assertFalse(result.ok)
        self.assertIn("matches neither", result.message)
        self.assertEqual(self.forge_file.read_bytes(),
                         b"store update bytes")

    def test_install_file_fsyncs_the_temp_before_replacing(self):
        src = self.tmp / "src.bin"
        src.write_bytes(b"x" * 100)
        dst = self.tmp / "dst.bin"
        with mock.patch("forgehand.handler._fsync") as fsync:
            self.handler._install_file(src, dst)
        self.assertEqual(dst.read_bytes(), b"x" * 100)
        self.assertIn(
            mock.call(dst.with_name(dst.name + ".forgehand-new")),
            fsync.call_args_list)

    def test_stale_window_is_a_small_multiple_of_the_heartbeat(self):
        # The stale window is what a crashed run locks later
        # launches out for, and the DLL stops the game on a
        # failed sync: four missed heartbeats (twenty
        # minutes) is the line between a slow run and a dead
        # one, not two hours.
        from forgehand.handler import LOCK_HEARTBEAT_SECONDS
        self.assertEqual(LOCK_STALE_SECONDS,
                         4 * LOCK_HEARTBEAT_SECONDS)


class LogSafetyTests(unittest.TestCase):
    """Logging must never raise: it is called inside the
    error handlers of apply, restore and sync."""

    def test_log_and_apply_survive_an_unwritable_data_dir(self):
        tmp = Path(tempfile.mkdtemp(prefix="forgehand-log-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        game = tmp / "game"
        forge_file = game / FORGE_REL
        forge_file.parent.mkdir(parents=True)
        build_fixture_forge(forge_file)
        blocker = tmp / "blocker"
        blocker.write_bytes(b"a file where the folder belongs")
        handler = Handler(game, FORGE_REL, data_dir=blocker)
        handler.log("anything")  # must not raise
        mod = tmp / "0001.data"
        mod.write_bytes(mod_payload({111: b"CHANGED" * 20}))
        result = handler.apply([mod])
        self.assertFalse(result.ok)


class EmptyModsCertificationTests(GuardCase):
    """An empty mods folder only certifies vanilla when the
    game file hashes to the recorded vanilla forge."""

    def empty_folder(self):
        empty = self.tmp / "empty-mods"
        empty.mkdir()
        return empty

    def test_an_empty_sync_does_not_certify_a_changed_forge(self):
        self.apply_one_mod()
        self.assertTrue(self.handler.restore().ok)
        tampered = self.tamper_forge()
        result = self.handler.sync(self.empty_folder())
        self.assertFalse(result.ok, result.message)
        self.assertIn("does not match the recorded vanilla",
                      result.message)
        self.assertEqual(self.forge_file.read_bytes(), tampered)

    def test_an_empty_sync_reports_vanilla_when_it_is(self):
        self.apply_one_mod()
        self.assertTrue(self.handler.restore().ok)
        result = self.handler.sync(self.empty_folder())
        self.assertTrue(result.ok, result.message)
        self.assertIn("vanilla state", result.message)


class EntryNameCaseTests(GuardCase):
    """Windows treats file names case-insensitively; a
    numbered payload whose name differs only in case is the
    same name. A name-only payload keeps exact matching."""

    def test_a_case_renamed_numbered_payload_applies(self):
        mod = self.write_mod("0001_-_acvi_test_a.data",
                             mod_payload({111: b"CHANGED" * 20}))
        result = self.handler.apply([mod])
        self.assertTrue(result.ok, result.message)

    def test_a_case_renamed_name_only_payload_is_refused(self):
        mod = self.write_mod("acvi_test_a.data",
                             mod_payload({111: b"CHANGED" * 20}))
        result = self.handler.apply([mod])
        self.assertFalse(result.ok)


class BareNumberPayloadTests(GuardCase):
    """A bare-number payload is checked against its entry's
    contents: no shared resource, no apply."""

    def test_a_bare_number_payload_for_the_wrong_entry(self):
        # Entry 2 holds resource 555; this payload holds the
        # resources of entry 1 (111 and 222).
        mod = self.write_mod("0002.data",
                             mod_payload({111: b"CHANGED" * 20}))
        result = self.handler.apply([mod])
        self.assertFalse(result.ok)
        self.assertIn("shares no resource", result.message)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)

    def test_a_bare_number_payload_with_overlap_applies(self):
        mod = self.write_mod("0001.data",
                             mod_payload({222: b"OTHER" * 24}))
        result = self.handler.apply([mod])
        self.assertTrue(result.ok, result.message)


class LinkedForgeTests(GuardCase):
    """A forge that is a link is refused, never silently
    replaced by a regular file."""

    def link_forge_to(self, target_bytes):
        target = self.tmp / "real-forge.bin"
        target.write_bytes(target_bytes)
        self.forge_file.unlink()
        try:
            self.forge_file.symlink_to(target)
        except OSError:
            self.skipTest("this platform would not create "
                          "a symlink")
        return target

    def test_apply_refuses_a_symlinked_forge(self):
        target = self.link_forge_to(self.original_bytes)
        mod = self.write_mod(MOD_NAME,
                             mod_payload({111: b"CHANGED" * 20}))
        result = self.handler.apply([mod])
        self.assertFalse(result.ok)
        self.assertIn("is a link", result.message)
        self.assertTrue(self.forge_file.is_symlink())
        self.assertEqual(target.read_bytes(),
                         self.original_bytes)

    def test_restore_refuses_a_symlinked_forge(self):
        self.apply_one_mod()
        built = self.forge_file.read_bytes()
        self.link_forge_to(built)
        result = self.handler.restore()
        self.assertFalse(result.ok)
        self.assertIn("is a link", result.message)
        self.assertTrue(self.forge_file.is_symlink())

    def test_apply_refuses_a_hardlinked_forge(self):
        other = self.game / "other-name.forge"
        try:
            os.link(self.forge_file, other)
        except OSError:
            self.skipTest("this platform would not create "
                          "a hard link")
        mod = self.write_mod(MOD_NAME,
                             mod_payload({111: b"CHANGED" * 20}))
        result = self.handler.apply([mod])
        self.assertFalse(result.ok)
        self.assertIn("more than one name", result.message)


class HelperTrustTests(GuardCase):
    """A helper binary planted in the data folder is never
    picked up: that folder is where downloaded mods go."""

    def test_a_planted_helper_is_ignored(self):
        self.data.mkdir(parents=True, exist_ok=True)
        (self.data / "lzo999").write_bytes(b"planted")
        (self.data / "lzo999.exe").write_bytes(b"planted")
        with mock.patch.dict(os.environ):
            os.environ.pop("FORGE_LZO999", None)
            Handler(self.game, FORGE_REL, data_dir=self.data)
            self.assertNotIn("FORGE_LZO999", os.environ)


class NoOpFastPathTests(GuardCase):
    """The no-op sync may skip the full forge hash only while
    the recorded size and modification time still match; the
    backup is always hashed in full."""

    def sync_one_mod(self):
        self.write_mod(MOD_NAME,
                       mod_payload({111: b"CHANGED" * 20}))
        result = self.handler.sync(self.mods)
        self.assertEqual(result.action, "applied")

    def hashed_paths(self, spy):
        return [call.args[0] for call in spy.call_args_list]

    def test_the_noop_sync_skips_the_forge_hash_on_a_match(self):
        self.sync_one_mod()
        with mock.patch("forgehand.handler.sha256_file",
                        wraps=sha256_file) as spy:
            result = self.handler.sync(self.mods)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.action, "none")
        hashed = self.hashed_paths(spy)
        self.assertNotIn(self.handler.forge_path, hashed)
        self.assertIn(self.handler.backup_path, hashed)

    def test_the_noop_sync_falls_back_when_the_mtime_moves(self):
        self.sync_one_mod()
        st = self.forge_file.stat()
        os.utime(self.forge_file,
                 ns=(st.st_atime_ns, st.st_mtime_ns + 1000000))
        with mock.patch("forgehand.handler.sha256_file",
                        wraps=sha256_file) as spy:
            result = self.handler.sync(self.mods)
        self.assertTrue(result.ok, result.message)
        self.assertEqual(result.action, "none")
        self.assertIn(self.handler.forge_path,
                      self.hashed_paths(spy))


class MultiGuardCase(unittest.TestCase):
    """Two fixture forges and the multi-forge sync."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="forgehand-mguard-"))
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

    def apply_both(self):
        self.write_mod(MOD_NAME,
                       mod_payload({111: b"CHANGED" * 20}))
        self.write_mod(ROOT_MOD_NAME,
                       root_mod_payload({777: b"ROOTED" * 20}))
        result = self.syncer.sync(self.mods)
        self.assertTrue(result.ok, result.message)
        self.assertNotEqual(self.dlc_file.read_bytes(),
                            self.dlc_original)
        self.assertNotEqual(self.root_file.read_bytes(),
                            self.root_original)

    def root_journal_path(self):
        return self.data / "journal-datapc.forge.json"


class DamagedJournalSyncTests(MultiGuardCase):
    """A journal that cannot be read fails the sync; the forge
    it belongs to is never just left out in silence."""

    def test_a_damaged_journal_fails_the_sync(self):
        self.apply_both()
        self.root_journal_path().write_bytes(b"not json {")
        result = self.syncer.sync(self.mods)
        self.assertFalse(result.ok, result.message)
        self.assertIn("journal-datapc.forge.json", result.message)
        self.assertIn("damaged", result.message)

    def test_a_damaged_journal_fails_an_otherwise_empty_sync(self):
        # The sharp case: the damaged journal is the only sign
        # its forge was ever touched, so nothing else in the
        # sync would notice it at all.
        self.write_mod(ROOT_MOD_NAME,
                       root_mod_payload({777: b"ROOTED" * 20}))
        self.assertTrue(self.syncer.sync(self.mods).ok)
        self.root_journal_path().write_bytes(b"not json {")
        (self.mods / ROOT_MOD_NAME).unlink()
        result = self.syncer.sync(self.mods)
        self.assertFalse(result.ok, result.message)
        self.assertIn("damaged", result.message)

    def test_multi_sync_creates_the_mods_folder(self):
        missing = self.tmp / "fresh-mods"
        result = self.syncer.sync(missing)
        self.assertTrue(result.ok, result.message)
        self.assertTrue(missing.is_dir())


class RestoreCommandTests(MultiGuardCase):
    """The restore command covers every journaled forge, the
    way the uninstall instructions describe; --forge still
    names just one."""

    def run_cli(self, *extra):
        return cli_main(["--game", str(self.game),
                         "--data-dir", str(self.data), *extra])

    def test_restore_command_restores_every_forge(self):
        self.write_mod(MOD_NAME,
                       mod_payload({111: b"CHANGED" * 20}))
        self.write_mod(ROOT_MOD_NAME,
                       root_mod_payload({777: b"ROOTED" * 20}))
        rc = self.run_cli("sync", "--mods", str(self.mods))
        self.assertEqual(rc, 0)
        self.assertNotEqual(self.dlc_file.read_bytes(),
                            self.dlc_original)
        self.assertNotEqual(self.root_file.read_bytes(),
                            self.root_original)
        rc = self.run_cli("restore")
        self.assertEqual(rc, 0)
        self.assertEqual(self.dlc_file.read_bytes(),
                         self.dlc_original)
        self.assertEqual(self.root_file.read_bytes(),
                         self.root_original)

    def test_restore_command_with_forge_restores_only_it(self):
        self.apply_both()
        rc = self.run_cli("--forge", FORGE_REL, "restore")
        self.assertEqual(rc, 0)
        self.assertEqual(self.dlc_file.read_bytes(),
                         self.dlc_original)
        self.assertNotEqual(self.root_file.read_bytes(),
                            self.root_original)

    def test_restore_all_reports_a_damaged_journal(self):
        self.apply_both()
        self.root_journal_path().write_bytes(b"not json {")
        result = self.syncer.restore()
        self.assertFalse(result.ok, result.message)
        self.assertIn("damaged", result.message)
        # the forge whose journal is fine was still restored
        self.assertEqual(self.dlc_file.read_bytes(),
                         self.dlc_original)

    def test_restore_all_with_nothing_to_do(self):
        result = self.syncer.restore()
        self.assertTrue(result.ok, result.message)
        self.assertIn("nothing to restore", result.message)
        self.assertEqual(self.dlc_file.read_bytes(),
                         self.dlc_original)
        self.assertEqual(self.root_file.read_bytes(),
                         self.root_original)


class WrongShapeJournalTests(GuardCase):
    """A journal holding valid JSON of the wrong shape counts
    as damaged everywhere, including status, which reads journal
    fields directly."""

    def test_status_reports_a_wrong_shape_journal_as_damaged(self):
        self.handler.journal_path.parent.mkdir(parents=True,
                                               exist_ok=True)
        self.handler.journal_path.write_text("[1, 2, 3]",
                                             encoding="utf-8")
        lines = self.handler.status()
        self.assertTrue(any("damaged" in line for line in lines),
                        lines)

    def test_apply_refuses_a_wrong_shape_journal_plainly(self):
        self.handler.journal_path.parent.mkdir(parents=True,
                                               exist_ok=True)
        self.handler.journal_path.write_text("[1, 2, 3]",
                                             encoding="utf-8")
        mod = self.write_mod(MOD_NAME,
                             mod_payload({111: b"CHANGED" * 20}))
        result = self.handler.apply([mod])
        self.assertFalse(result.ok, result.message)
        self.assertIn("damaged", result.message)
        self.assertEqual(self.forge_file.read_bytes(),
                         self.original_bytes)


class RunLockRaceInjectionTests(unittest.TestCase):
    """The atomic create, pinned deterministically: a racer who
    wins the lock in the takeover window (after the stale file
    is removed, before the retry) must block the run, and the
    racer's stamp must survive. The old read-then-write acquire
    wrote over the racer and reported success, so this test
    goes red if the atomic create is ever lost."""

    def test_a_racer_in_the_takeover_window_wins(self):
        tmp = Path(tempfile.mkdtemp(prefix="forgehand-race-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        lock = RunLock(tmp)
        stale = time.time() - LOCK_STALE_SECONDS - 60
        lock.path.write_text(f"{stale}\n", encoding="ascii",
                             newline="")
        racer_stamp = time.time()
        real_remove = RunLock._remove_lock_file

        def remove_then_race(self_lock):
            real_remove(self_lock)
            self_lock.path.write_text(f"{racer_stamp}\n",
                                      encoding="ascii",
                                      newline="")

        with mock.patch.object(RunLock, "_remove_lock_file",
                               remove_then_race):
            with self.assertRaises(HandlerError):
                lock.acquire()
        self.assertEqual(
            float(lock.path.read_text(encoding="ascii").strip()),
            racer_stamp)


if __name__ == "__main__":
    unittest.main()
