"""Tests for the resource container layer.

Synthetic fixtures are built by hand in this file. The real payload
checks are env-gated at the bottom.
"""
import os
import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from forgeprobe.container import (ContainerError, DataContainer, Resource,
                                  merge_containers)


def make_resource(fid, name, data, chash=0x1234ABCD):
    body = struct.pack("<BQI", 1, fid, chash) + data
    return Resource(fid, 0, chash, name.encode(), b"\x00", body)


class ContainerTests(unittest.TestCase):
    def setUp(self):
        self.resources = [
            make_resource(111, "First", b"hello" * 10),
            make_resource(222, "Second", b"world" * 100),
            make_resource(333, "Third", b"!"),
        ]
        self.data = DataContainer(list(self.resources)).rebuild()

    def test_round_trip(self):
        c = DataContainer.parse(self.data)
        self.assertEqual(c.rebuild(), self.data)
        self.assertEqual([r.file_id for r in c.resources], [111, 222, 333])
        self.assertEqual(c.check_body_headers(), [])

    def test_table_size(self):
        c = DataContainer.parse(self.data)
        self.assertEqual(c.table_size, 2 + 3 * 14)

    def test_replace_same_size(self):
        c = DataContainer.parse(self.data)
        body = bytearray(c.get(222).body)
        body[20] ^= 0xFF
        c.replace_body(222, bytes(body))
        again = DataContainer.parse(c.rebuild())
        self.assertEqual(again.get(222).body, bytes(body))
        self.assertEqual(again.get(111).body, c.get(111).body)

    def test_replace_resized(self):
        c = DataContainer.parse(self.data)
        c.replace_body(333, c.get(333).body + b"extra bytes here")
        again = DataContainer.parse(c.rebuild())
        self.assertTrue(again.get(333).body.endswith(b"extra bytes here"))
        self.assertEqual(again.check_body_headers(), [])


class ParseBoundsTests(unittest.TestCase):
    def test_record_size_inflated_past_the_payload(self):
        data = bytearray(
            DataContainer([make_resource(111, "First", b"hello")]).rebuild())
        # The table record for the only resource starts at offset 2;
        # its size field sits after the 8 byte file_id.
        size_at = 2 + 8
        claimed = struct.unpack_from("<I", data, size_at)[0]
        struct.pack_into("<I", data, size_at, claimed + 10)
        with self.assertRaises(ContainerError):
            DataContainer.parse(bytes(data))

    def test_name_length_past_the_payload(self):
        # A record that claims a 64 byte name and a matching record
        # size but carries only a short name and an empty body. The
        # name slice alone would come back short without a check.
        head = struct.pack("<III", 0x1234ABCD, 0, 64)
        record = head + b"Short"
        claimed_size = 12 + 64
        toc = struct.pack("<QIH", 111, claimed_size, 0)
        data = struct.pack("<H", 1) + toc + record
        with self.assertRaises(ContainerError):
            DataContainer.parse(data)

    def test_payload_cut_mid_record(self):
        data = DataContainer(
            [make_resource(111, "First", b"hello" * 10)]).rebuild()
        with self.assertRaises(ContainerError):
            DataContainer.parse(data[:-3])

    def test_sizes_that_do_not_fit_the_record(self):
        data = bytearray(
            DataContainer([make_resource(111, "First", b"hello")]).rebuild())
        # The record head follows the count and one table entry.
        head_at = 2 + 14
        struct.pack_into("<I", data, head_at + 8, 100000)  # name_len
        with self.assertRaises(ContainerError):
            DataContainer.parse(bytes(data))


class RebuildBoundsTests(unittest.TestCase):
    def test_too_many_resources_for_the_count_field(self):
        c = DataContainer([make_resource(i, "x", b"") for i in range(65536)])
        with self.assertRaises(ContainerError):
            c.rebuild()

    def test_record_too_big_for_the_size_field(self):
        class OversizedResource(Resource):
            @property
            def record_size(self):
                return 0x100000000

        big = OversizedResource(111, 0, 0x1234ABCD, b"First", b"\x00", b"body")
        with self.assertRaises(ContainerError):
            DataContainer([big]).rebuild()


class MergeTests(unittest.TestCase):
    def setUp(self):
        self.base = DataContainer([
            make_resource(111, "First", b"a" * 50),
            make_resource(222, "Second", b"b" * 50),
            make_resource(333, "Third", b"c" * 50),
        ])

    def variant(self, edits):
        rs = []
        for r in self.base.resources:
            body = edits.get(r.file_id, r.body)
            rs.append(Resource(r.file_id, r.flags, r.class_hash,
                               r.name, r.gap, body))
        return DataContainer(rs)

    def test_disjoint_changes_combine(self):
        a = self.variant({111: struct.pack("<BQI", 1, 111, 0x1234ABCD) + b"A" * 50})
        b = self.variant({222: struct.pack("<BQI", 1, 222, 0x1234ABCD) + b"B" * 50})
        merged, report = merge_containers(self.base, [a, b])
        self.assertIn(b"A" * 50, merged.get(111).body)
        self.assertIn(b"B" * 50, merged.get(222).body)
        self.assertEqual(report.conflicts, [])
        self.assertEqual(report.applied, {111: 0, 222: 1})
        DataContainer.parse(merged.rebuild())

    def test_later_mod_wins_a_conflict(self):
        a = self.variant({111: struct.pack("<BQI", 1, 111, 0x1234ABCD) + b"A" * 50})
        b = self.variant({111: struct.pack("<BQI", 1, 111, 0x1234ABCD) + b"Z" * 50})
        merged, report = merge_containers(self.base, [a, b])
        self.assertIn(b"Z" * 50, merged.get(111).body)
        self.assertEqual(len(report.conflicts), 1)
        self.assertEqual(report.conflicts[0][2], 1)

    def test_missing_resource_is_reported_not_deleted(self):
        partial = DataContainer([self.base.resources[0]])
        merged, report = merge_containers(self.base, [partial])
        self.assertEqual(len(merged.resources), 3)
        self.assertEqual(len(report.missing), 2)

    def test_duplicate_in_the_base_is_reported(self):
        base = DataContainer([
            make_resource(111, "First", b"a" * 50),
            make_resource(222, "Second", b"b" * 50),
            make_resource(111, "First again", b"a" * 60),
        ])
        merged, report = merge_containers(base, [])
        self.assertEqual(report.duplicates, [("base", 111)])
        self.assertEqual(len(merged.resources), 3)

    def test_duplicate_in_a_mod_first_wins_without_a_conflict(self):
        first = struct.pack("<BQI", 1, 111, 0x1234ABCD) + b"A" * 50
        second = struct.pack("<BQI", 1, 111, 0x1234ABCD) + b"Z" * 50
        mod = DataContainer([
            Resource(111, 0, 0x1234ABCD, b"First", b"\x00", first),
            Resource(111, 0, 0x1234ABCD, b"First", b"\x00", second),
            self.base.resources[1],
            self.base.resources[2],
        ])
        merged, report = merge_containers(self.base, [mod])
        self.assertEqual(report.duplicates, [(0, 111)])
        self.assertEqual(report.conflicts, [])
        self.assertEqual(report.applied, {111: 0})
        self.assertIn(b"A" * 50, merged.get(111).body)

    def test_duplicate_addition_is_reported_once(self):
        mod = DataContainer(list(self.base.resources) + [
            make_resource(999, "Extra", b"n" * 10),
            make_resource(999, "Extra again", b"n" * 20),
        ])
        merged, report = merge_containers(self.base, [mod])
        self.assertEqual(report.duplicates, [(0, 999)])
        self.assertEqual(report.added, [(999, 0)])
        self.assertEqual(
            [r.file_id for r in merged.resources].count(999), 1)


@unittest.skipUnless(os.environ.get("FORGE_SAMPLE"),
                     "set FORGE_SAMPLE to a real .forge to run")
class RealContainerTests(unittest.TestCase):
    def test_jacob_entry_round_trip(self):
        from forgeprobe.forge import Forge
        fg = Forge.open(os.environ["FORGE_SAMPLE"])
        d = fg.extract_entry(fg.entries[2185])
        c = DataContainer.parse(d)
        self.assertEqual(len(c.resources), 357)
        self.assertEqual(c.rebuild(), d)
        self.assertEqual(c.check_body_headers(), [])


if __name__ == "__main__":
    unittest.main()
