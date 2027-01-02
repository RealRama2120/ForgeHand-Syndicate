"""Tests for the forge container reader and writer.

The fixture is a small synthetic forge built by hand in this file,
following the layout the reader implements. It tests the code paths
(open, verify, extract, rebuild), not the real game format. The real
file checks live in the env-gated test at the bottom.
"""
import os
import shutil
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from forgeprobe import forge as forge_module
from forgeprobe.forge import (BLOCK_MAGIC, Forge, ForgeError, adler_zero,
                              crc32, lzo_compress_blocks)

MAGIC = b"scimitar"


def make_payload(payload: bytes, kind: str) -> bytes:
    """Wrap raw payload bytes in one block set with the given checksum."""
    blocks = [payload[i:i + 32768] for i in range(0, len(payload), 32768)]
    if not blocks:
        blocks = [b""]
    out = bytearray()
    out += struct.pack("<QhBHHI", BLOCK_MAGIC, 2, 1, 32768, 32768, len(blocks))
    for b in blocks:
        out += struct.pack("<II", len(b), len(b))
    for b in blocks:
        chk = adler_zero(b) if kind == "adler0" else crc32(b)
        out += struct.pack("<I", chk)
        out += b
    return bytes(out)


def build_forge(path: Path, stock: bool = False):
    entries = [
        (16, "GlobalMetaFile", b"\x01\x02\x03\x04" * 8, "special"),
        (105168162301, "LIB_Test_DiffuseMap", make_payload(b"A" * 40000, "adler0"), "stock"),
        (68321707581, "ACVI_Test", make_payload(b"B" * 5000, "crc32") + b"TRAILER", "repacked"),
    ]
    count = len(entries)
    dh_at = 1050
    sec_at = dh_at + 44
    idx_at = sec_at + 48
    # Stock files carry one extra all zero record after the last entry
    # in both tables, and their section end field holds the full count
    # instead of count minus one (provenance item 23).
    extra = 1 if stock else 0
    name_at = idx_at + (count + extra) * 20
    gap = b"\x00" * 64
    first_payload = name_at + (count + extra) * 192 + len(gap)

    offsets = []
    pos = first_payload
    for _fid, _name, blob, _kind in entries:
        offsets.append(pos)
        pos += len(blob)
    total = pos
    padding = (-total) % 32768

    header = bytearray(dh_at)
    header[0:8] = MAGIC
    struct.pack_into("<i", header, 9, 27)
    struct.pack_into("<q", header, 13, dh_at)
    struct.pack_into("<I", header, 20, 4096)
    struct.pack_into("<I", header, 28, 256)

    dh1 = struct.pack("<i4iqiiq", count, 2, 0, 0, 0, -1, 5000, 1, sec_at)
    dh2 = struct.pack("<iiqqiiqq", count, 2, idx_at, -1, 0,
                      count if stock else count - 1,
                      name_at, name_at + (count + extra) * 192)
    with path.open("wb") as f:
        f.write(header)
        f.write(dh1)
        f.write(dh2)
        for (fid, _n, blob, _k), off in zip(entries, offsets):
            f.write(struct.pack("<qqi", off, fid, len(blob)))
        if stock:
            f.write(b"\x00" * 20)
        for fid, name, blob, _k in entries:
            rec = bytearray(192)
            struct.pack_into("<i", rec, 0, len(blob))
            raw = name.encode()
            rec[44:44 + len(raw)] = raw
            f.write(rec)
        if stock:
            f.write(b"\x00" * 192)
        f.write(gap)
        for _fid, _n, blob, _k in entries:
            f.write(blob)
        f.write(b"\x00" * padding)
    return entries


class ForgeCodeTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="forgehand-forge-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.file = self.dir / "tiny.forge"
        self.entries = build_forge(self.file)

    def test_adler_zero_matches_reference_values(self):
        # zero-start Adler over the sample set-1 block bytes pattern
        data = bytes(range(256)) * 4
        a = 0
        b = 0
        for x in data:
            a = (a + x) % 65521
            b = (b + a) % 65521
        self.assertEqual(adler_zero(data), (b << 16) | a)

    def test_open_and_list(self):
        fg = Forge.open(self.file)
        self.assertEqual(fg.version, 27)
        self.assertEqual(len(fg.entries), 3)
        self.assertEqual(fg.entries[1].name, "LIB_Test_DiffuseMap")
        self.assertEqual(fg.entries[2].file_id, 68321707581)

    def test_verify_kinds(self):
        fg = Forge.open(self.file)
        self.assertEqual(fg.verify_entry(fg.entries[0]), "special")
        self.assertEqual(fg.verify_entry(fg.entries[1]), "stock")
        self.assertEqual(fg.verify_entry(fg.entries[2]), "repacked-trailer")

    def test_extract_raw_blocks(self):
        fg = Forge.open(self.file)
        self.assertEqual(fg.extract_entry(fg.entries[1]), b"A" * 40000)
        self.assertEqual(fg.extract_entry(fg.entries[2]), b"B" * 5000)

    def test_rebuild_byte_identical(self):
        fg = Forge.open(self.file)
        out = self.dir / "rebuilt.forge"
        fg.rebuild(out)
        self.assertEqual(self.file.read_bytes(), out.read_bytes())

    def test_stock_style_opens_and_rebuilds_identical(self):
        stock_file = self.dir / "tiny_stock.forge"
        build_forge(stock_file, stock=True)
        fg = Forge.open(stock_file)
        self.assertEqual(len(fg.entries), 3)
        self.assertEqual(fg.entries[1].name, "LIB_Test_DiffuseMap")
        self.assertEqual(fg.verify_entry(fg.entries[1]), "stock")
        out = self.dir / "rebuilt_stock.forge"
        fg.rebuild(out)
        self.assertEqual(stock_file.read_bytes(), out.read_bytes())


def make_payload_mixed(payload: bytes, kinds) -> bytes:
    """One block set whose blocks use the given checksum kind each."""
    blocks = [payload[i:i + 32768] for i in range(0, len(payload), 32768)]
    if not blocks:
        blocks = [b""]
    out = bytearray()
    out += struct.pack("<QhBHHI", BLOCK_MAGIC, 2, 1, 32768, 32768, len(blocks))
    for b in blocks:
        out += struct.pack("<II", len(b), len(b))
    for b, kind in zip(blocks, kinds):
        chk = adler_zero(b) if kind == "adler0" else crc32(b)
        out += struct.pack("<I", chk)
        out += b
    return bytes(out)


def build_custom_forge(path: Path, blobs):
    """A forge whose entries are exactly the given stored payloads."""
    count = len(blobs)
    dh_at = 1050
    sec_at = dh_at + 44
    idx_at = sec_at + 48
    name_at = idx_at + count * 20
    gap = b"\x00" * 64
    first_payload = name_at + count * 192 + len(gap)
    offsets = []
    pos = first_payload
    for blob in blobs:
        offsets.append(pos)
        pos += len(blob)
    padding = (-pos) % 32768
    header = bytearray(dh_at)
    header[0:8] = MAGIC
    struct.pack_into("<i", header, 9, 27)
    struct.pack_into("<q", header, 13, dh_at)
    dh1 = struct.pack("<i4iqiiq", count, 2, 0, 0, 0, -1, 5000, 1, sec_at)
    dh2 = struct.pack("<iiqqiiqq", count, 2, idx_at, -1, 0, count - 1,
                      name_at, name_at + count * 192)
    with path.open("wb") as f:
        f.write(header)
        f.write(dh1)
        f.write(dh2)
        for i, blob in enumerate(blobs):
            f.write(struct.pack("<qqi", offsets[i], 1000 + i, len(blob)))
        for i, blob in enumerate(blobs):
            rec = bytearray(192)
            struct.pack_into("<i", rec, 0, len(blob))
            nm = f"Entry{i}".encode()
            rec[44:44 + len(nm)] = nm
            f.write(rec)
        f.write(gap)
        for blob in blobs:
            f.write(blob)
        f.write(b"\x00" * padding)


class ChecksumKindTests(unittest.TestCase):
    def blocks(self, datas, kinds):
        out = []
        for data, kind in zip(datas, kinds):
            chk = adler_zero(data) if kind == "adler0" else crc32(data)
            out.append((len(data), data, chk))
        return out

    def test_all_blocks_adler(self):
        blocks = self.blocks([b"a" * 10, b"b" * 20], ["adler0", "adler0"])
        self.assertEqual(Forge.checksum_kind(blocks), "adler0")

    def test_all_blocks_crc(self):
        blocks = self.blocks([b"a" * 10, b"b" * 20], ["crc32", "crc32"])
        self.assertEqual(Forge.checksum_kind(blocks), "crc32")

    def test_later_block_corrupted_is_bad(self):
        # Regression: the kind used to be decided by the first block
        # alone, so a set whose later blocks were damaged still
        # reported its kind as good.
        blocks = self.blocks([b"a" * 10, b"b" * 20], ["adler0", "adler0"])
        usize, stored, _chk = blocks[1]
        blocks[1] = (usize, stored, 0xDEADBEEF)
        self.assertEqual(Forge.checksum_kind(blocks), "bad")

    def test_first_block_corrupted_is_bad(self):
        blocks = self.blocks([b"a" * 10, b"b" * 20], ["crc32", "crc32"])
        usize, stored, _chk = blocks[0]
        blocks[0] = (usize, stored, 12345)
        self.assertEqual(Forge.checksum_kind(blocks), "bad")

    def test_mixed_kinds_are_bad(self):
        blocks = self.blocks([b"a" * 10, b"b" * 20], ["adler0", "crc32"])
        self.assertEqual(Forge.checksum_kind(blocks), "bad")

    def test_empty_block_list_is_bad(self):
        self.assertEqual(Forge.checksum_kind([]), "bad")


class ChecksumEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="forgehand-forge-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.file = self.dir / "custom.forge"

    def test_second_block_damage_marks_entry_broken(self):
        payload = make_payload(b"A" * 40000, "adler0")
        # The second block checksum sits after the set header (19),
        # the two size pairs (16), the first checksum (4) and the
        # first block (32768).
        at = 19 + 16 + 4 + 32768
        bad = bytearray(payload)
        struct.pack_into("<I", bad, at,
                         struct.unpack_from("<I", bad, at)[0] ^ 0xFFFFFFFF)
        build_custom_forge(self.file, [bytes(bad)])
        fg = Forge.open(self.file)
        self.assertEqual(fg.verify_entry(fg.entries[0]), "broken")

    def test_mixed_kind_entry_is_broken(self):
        payload = make_payload_mixed(b"A" * 40000, ["adler0", "crc32"])
        build_custom_forge(self.file, [payload])
        fg = Forge.open(self.file)
        self.assertEqual(fg.verify_entry(fg.entries[0]), "broken")


class OpenValidationTests(unittest.TestCase):
    # Field offsets inside the tiny fixture built by build_forge
    # (stock layout): the first data header starts at 1050 and the
    # section header at 1094; the index table starts at 1142 and
    # the name table at 1202.
    DH_OFF = 13
    VERSION_OFF = 9
    COUNT = 1050
    SEC_OFF = 1050 + 36
    IDX_OFF = 1094 + 8
    NAME_OFF = 1094 + 32
    ENTRY1_OFF = 1142 + 20
    ENTRY1_SIZE = 1142 + 20 + 16
    ENTRY1_NAME_SIZE = 1202 + 192

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="forgehand-forge-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.file = self.dir / "tiny.forge"
        build_forge(self.file)

    def patch(self, offset, fmt, value):
        data = bytearray(self.file.read_bytes())
        struct.pack_into(fmt, data, offset, value)
        self.file.write_bytes(bytes(data))

    def assert_refused(self):
        with self.assertRaises(ForgeError):
            Forge.open(self.file)

    def test_missing_file_is_a_forge_error(self):
        with self.assertRaises(ForgeError):
            Forge.open(self.dir / "nope.forge")

    def test_unsupported_versions_are_refused(self):
        # Only version 27 is read. Neighbouring and far off
        # versions used to sail through open and be parsed as if
        # the layout matched; each must now be refused, with the
        # version found named in the message.
        for bad in (26, 28, 99):
            with self.subTest(version=bad):
                self.patch(self.VERSION_OFF, "<i", bad)
                with self.assertRaises(ForgeError) as caught:
                    Forge.open(self.file)
                self.assertIn(str(bad), str(caught.exception))

    def test_negative_first_data_header_offset(self):
        self.patch(self.DH_OFF, "<q", -5)
        self.assert_refused()

    def test_first_data_header_offset_beyond_file(self):
        self.patch(self.DH_OFF, "<q", 10 ** 12)
        self.assert_refused()

    def test_absurd_entry_count(self):
        self.patch(self.COUNT, "<i", 10 ** 7)
        self.assert_refused()

    def test_negative_entry_count(self):
        self.patch(self.COUNT, "<i", -3)
        self.assert_refused()

    def test_section_offset_beyond_file(self):
        self.patch(self.SEC_OFF, "<q", 10 ** 12)
        self.assert_refused()

    def test_index_offset_beyond_file(self):
        self.patch(self.IDX_OFF, "<q", 10 ** 12)
        self.assert_refused()

    def test_name_table_offset_negative(self):
        self.patch(self.NAME_OFF, "<q", -100)
        self.assert_refused()

    def test_entry_negative_size(self):
        self.patch(self.ENTRY1_SIZE, "<i", -1)
        self.patch(self.ENTRY1_NAME_SIZE, "<i", -1)
        self.assert_refused()

    def test_entry_negative_offset(self):
        self.patch(self.ENTRY1_OFF, "<q", -8)
        self.assert_refused()

    def test_entry_extending_past_end_of_file(self):
        size = self.file.stat().st_size
        self.patch(self.ENTRY1_OFF, "<q", size - 10)
        self.assert_refused()


class RebuildSafetyTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="forgehand-forge-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.file = self.dir / "tiny.forge"
        build_forge(self.file)
        self.fg = Forge.open(self.file)

    def test_refuses_to_overwrite_the_input(self):
        before = self.file.read_bytes()
        with self.assertRaises(ForgeError):
            self.fg.rebuild(self.file)
        self.assertEqual(self.file.read_bytes(), before)

    def test_unknown_replacement_entry_refused(self):
        out = self.dir / "out.forge"
        with self.assertRaises(ForgeError):
            self.fg.rebuild(out, {99: b"x"})
        self.assertFalse(out.exists())

    def test_oversize_replacement_refused_before_writing(self):
        class HugePayload(bytes):
            def __len__(self):
                return 2 ** 31

        out = self.dir / "out.forge"
        with self.assertRaises(ForgeError):
            self.fg.rebuild(out, {1: HugePayload(b"x")})
        self.assertFalse(out.exists())
        self.assertFalse((self.dir / "out.forge.tmp").exists())

    def test_replacement_round_trip(self):
        out = self.dir / "out.forge"
        new_payload = make_payload(b"C" * 5000, "adler0")
        self.fg.rebuild(out, {2: new_payload})
        fg2 = Forge.open(out)
        self.assertEqual(fg2.extract_entry(fg2.entries[2]), b"C" * 5000)
        self.assertEqual(fg2.verify_entry(fg2.entries[2]), "stock")
        self.assertEqual(fg2.extract_entry(fg2.entries[1]), b"A" * 40000)
        self.assertFalse((self.dir / "out.forge.tmp").exists())

    def test_no_replacement_still_byte_identical(self):
        out = self.dir / "out.forge"
        self.fg.rebuild(out)
        self.assertEqual(self.file.read_bytes(), out.read_bytes())

    def test_rebuild_with_no_entries_is_refused(self):
        # A zero entry forge used to rebuild into a zero byte
        # file: with no entries there is no header region to
        # copy, so the writer produced an empty output and
        # destroyed the target. It must refuse before writing.
        empty = self.dir / "empty.forge"
        build_custom_forge(empty, [])
        fg = Forge.open(empty)
        self.assertEqual(fg.entries, [])
        out = self.dir / "empty_out.forge"
        with self.assertRaises(ForgeError):
            fg.rebuild(out)
        self.assertFalse(out.exists())
        self.assertFalse((self.dir / "empty_out.forge.tmp").exists())


ECHO_HELPER = """
import struct, sys
data = sys.stdin.buffer.read()
pos = 0
out = bytearray()
while True:
    (n,) = struct.unpack_from('<I', data, pos)
    pos += 4
    if n == 0:
        break
    out += struct.pack('<I', n)
    out += data[pos:pos + n]
    pos += n
sys.stdout.buffer.write(bytes(out))
"""

DROP_HELPER = """
import struct, sys
data = sys.stdin.buffer.read()
(n,) = struct.unpack_from('<I', data, 0)
sys.stdout.buffer.write(struct.pack('<I', n) + data[4:4 + n])
"""

EXTRA_HELPER = ECHO_HELPER + """
sys.stdout.buffer.write(struct.pack('<I', 1) + b'q')
"""

OVERSIZE_HELPER = """
import struct, sys
data = sys.stdin.buffer.read()
(n,) = struct.unpack_from('<I', data, 0)
sys.stdout.buffer.write(struct.pack('<I', n + 1000) + data[4:4 + n])
"""

FAIL_HELPER = """
import sys
sys.exit(3)
"""

SLEEP_HELPER = """
import time
time.sleep(30)
"""


class LzoHelperProtocolTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="forgehand-forge-"))
        self.addCleanup(shutil.rmtree, self.dir, True)

    def write_helper(self, body, name="fake_lzo999.py", executable=True):
        p = self.dir / name
        p.write_text("#!/usr/bin/env python3\n" + body)
        if executable:
            p.chmod(0o755)
        if executable and sys.platform == "win32":
            # A script file cannot be run directly on Windows,
            # so the helper the code under test is pointed at
            # is a batch shim that runs the script with the
            # interpreter that is running the tests. (Verified
            # against the Windows build machine: a batch file
            # is run by subprocess, a script is not.)
            shim = self.dir / (Path(name).stem + ".bat")
            shim.write_bytes(
                b'@echo off\r\n"' + os.fsencode(sys.executable)
                + b'" "' + os.fsencode(str(p)) + b'"\r\n')
            return str(shim)
        return str(p)

    def run_with(self, helper, blocks):
        with mock.patch.dict(os.environ, {"FORGE_LZO999": helper}):
            return lzo_compress_blocks(blocks)

    def test_echo_helper_round_trip(self):
        helper = self.write_helper(ECHO_HELPER)
        blocks = [b"abc" * 50, b"z"]
        self.assertEqual(self.run_with(helper, blocks), blocks)

    def test_missing_helper_path_is_a_forge_error(self):
        with self.assertRaises(ForgeError):
            self.run_with(str(self.dir / "no_such_helper"), [b"data"])

    def test_non_executable_helper_is_a_forge_error(self):
        helper = self.write_helper(ECHO_HELPER, executable=False)
        with self.assertRaises(ForgeError):
            self.run_with(helper, [b"data"])

    def test_zero_length_block_refused(self):
        helper = self.write_helper(ECHO_HELPER)
        with self.assertRaises(ForgeError):
            self.run_with(helper, [b""])

    def test_helper_returning_fewer_blocks(self):
        helper = self.write_helper(DROP_HELPER)
        with self.assertRaises(ForgeError):
            self.run_with(helper, [b"one", b"two"])

    def test_helper_returning_extra_output(self):
        helper = self.write_helper(EXTRA_HELPER)
        with self.assertRaises(ForgeError):
            self.run_with(helper, [b"one"])

    def test_helper_frame_size_out_of_range(self):
        helper = self.write_helper(OVERSIZE_HELPER)
        with self.assertRaises(ForgeError):
            self.run_with(helper, [b"one"])

    def test_helper_nonzero_exit(self):
        helper = self.write_helper(FAIL_HELPER)
        with self.assertRaises(ForgeError):
            self.run_with(helper, [b"one"])

    def test_helper_timeout(self):
        helper = self.write_helper(SLEEP_HELPER)
        with mock.patch.object(forge_module, "_LZO_HELPER_TIMEOUT", 1):
            with self.assertRaises(ForgeError):
                self.run_with(helper, [b"one"])


class LzoSafetyTests(unittest.TestCase):
    """The decompressor boundary takes bytes from files ForgeHand
    did not write, so a bad stream must be an error, never a
    crash. The library binding used to be the plain
    lzo1x_decompress, which trusts its input: a fuzz pass over
    mutated streams segfaulted it on most inputs, and the empty
    block call crashed the process outright. The safe variant is
    bound now; these tests pin that corrupted input comes back
    as ForgeError (or, where a mutation still parses, as bytes
    of exactly the claimed size) and the process lives.
    """

    def setUp(self):
        try:
            self.sample = forge_module.lzo_compress(b"A" * 5000)
        except ForgeError:
            self.skipTest("LZO library not available")

    def test_round_trip_still_works(self):
        self.assertEqual(
            forge_module.lzo_decompress(self.sample, 5000),
            b"A" * 5000)

    def test_empty_block_raises_instead_of_crashing(self):
        with self.assertRaises(ForgeError):
            forge_module.lzo_decompress(b"", 0)
        with self.assertRaises(ForgeError):
            forge_module.lzo_decompress(b"", 5000)

    def test_mutated_streams_never_crash(self):
        good = self.sample
        variants = [b"\x00", b"\xff" * 64, bytes(256)]
        for cut in (1, 2, 3, len(good) // 2, len(good) - 1):
            variants.append(good[:cut])
        for at in (0, 1, 5, len(good) // 2, len(good) - 1):
            bad = bytearray(good)
            bad[at] ^= 0xFF
            variants.append(bytes(bad))
        for blob in variants:
            try:
                out = forge_module.lzo_decompress(blob, 5000)
            except ForgeError:
                continue
            self.assertEqual(len(out), 5000)


class ExtractCapTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="forgehand-forge-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.file = self.dir / "custom.forge"

    def test_claimed_size_out_of_proportion_is_refused(self):
        stored = b"\x00" * 100
        out = bytearray()
        out += struct.pack("<QhBHHI", BLOCK_MAGIC, 2, 1, 32768, 32768, 1)
        out += struct.pack("<II", 10_000_000, len(stored))
        out += struct.pack("<I", adler_zero(stored))
        out += stored
        build_custom_forge(self.file, [bytes(out)])
        fg = Forge.open(self.file)
        with self.assertRaises(ForgeError):
            fg.extract_entry(fg.entries[0])

    def test_block_claim_over_the_block_limit_is_refused(self):
        # One block claiming 40000 uncompressed bytes: over the
        # 32768 byte block limit of the format, even though the
        # stored stream is a genuine LZO stream for that much
        # data and the entry level cap (100 times the stored
        # size) would let it through. The per-block check must
        # refuse it before anything is decompressed.
        stored = forge_module.lzo_compress(b"\x00" * 40000)
        out = bytearray()
        out += struct.pack("<QhBHHI", BLOCK_MAGIC, 2, 1, 32768, 32768, 1)
        out += struct.pack("<II", 40000, len(stored))
        out += struct.pack("<I", adler_zero(stored))
        out += stored
        build_custom_forge(self.file, [bytes(out)])
        fg = Forge.open(self.file)
        with self.assertRaises(ForgeError):
            fg.extract_entry(fg.entries[0])

    def test_normal_entry_still_extracts(self):
        payload = make_payload(b"D" * 5000, "adler0")
        build_custom_forge(self.file, [payload])
        fg = Forge.open(self.file)
        self.assertEqual(fg.extract_entry(fg.entries[0]), b"D" * 5000)


@unittest.skipUnless(os.environ.get("FORGE_SAMPLE"),
                     "set FORGE_SAMPLE to a real .forge to run")
class RealFileTests(unittest.TestCase):
    def test_sample_opens_and_verifies(self):
        fg = Forge.open(os.environ["FORGE_SAMPLE"])
        self.assertEqual(fg.version, 27)
        self.assertGreater(len(fg.entries), 2000)
        states = {fg.verify_entry(e) for e in fg.entries}
        self.assertNotIn("broken", states)


if __name__ == "__main__":
    unittest.main()
