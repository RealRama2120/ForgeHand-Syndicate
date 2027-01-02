"""The resource container inside a decompressed .data payload.

Layout, read off real Syndicate payloads and cross-checked on every
record tried (see research/PROVENANCE.md item 18 and the follow-up
notes in STATUS.md):

    u16 resource count
    count x { u64 file_id, u32 record_size, u16 flags }   (the table)
    count x records, in table order:
        u32 class_hash, u32 body_size, u32 name_len,
        name bytes, gap bytes (usually one zero byte),
        body bytes (body_size of them)

A body starts with a 13 byte header: one byte of value 1, the same
file_id as u64, and the same class_hash as u32. The rest is the
resource's own data, which this module carries verbatim.

Records are addressed by file_id, never by name; names are not
guaranteed unique.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field

_TOC = struct.Struct("<QIH")     # 14 bytes
_REC = struct.Struct("<III")     # 12 bytes
_BODY_HDR = struct.Struct("<BQI")  # 13 bytes


class ContainerError(Exception):
    pass


@dataclass
class Resource:
    file_id: int
    flags: int
    class_hash: int
    name: bytes
    gap: bytes
    body: bytes

    @property
    def record_size(self) -> int:
        return _REC.size + len(self.name) + len(self.gap) + len(self.body)

    def body_header_ok(self) -> bool:
        if len(self.body) < _BODY_HDR.size:
            return False
        mark, fid, chash = _BODY_HDR.unpack_from(self.body, 0)
        return mark == 1 and fid == self.file_id and chash == self.class_hash


@dataclass
class DataContainer:
    resources: list = field(default_factory=list)

    @classmethod
    def parse(cls, data: bytes) -> "DataContainer":
        if len(data) < 2:
            raise ContainerError("payload too small for a container")
        count = struct.unpack_from("<H", data, 0)[0]
        toc_end = 2 + count * _TOC.size
        if toc_end > len(data):
            raise ContainerError("container table runs past the payload")
        toc = [_TOC.unpack_from(data, 2 + i * _TOC.size) for i in range(count)]
        resources = []
        pos = toc_end
        for fid, record_size, flags in toc:
            if pos + _REC.size > len(data):
                raise ContainerError(f"record for {fid} runs past the payload")
            if pos + record_size > len(data):
                raise ContainerError(f"record for {fid} runs past the payload")
            chash, body_size, name_len = _REC.unpack_from(data, pos)
            gap_len = record_size - _REC.size - name_len - body_size
            if gap_len < 0:
                raise ContainerError(f"record for {fid} has impossible sizes")
            name = data[pos + 12:pos + 12 + name_len]
            if len(name) != name_len:
                raise ContainerError(f"name for {fid} runs past the payload")
            gap_at = pos + 12 + name_len
            gap = data[gap_at:gap_at + gap_len]
            if len(gap) != gap_len:
                raise ContainerError(f"gap for {fid} runs past the payload")
            body_at = gap_at + gap_len
            body = data[body_at:body_at + body_size]
            if len(body) != body_size:
                raise ContainerError(f"body for {fid} runs past the payload")
            resources.append(Resource(fid, flags, chash, name, gap, body))
            pos += record_size
        if pos != len(data):
            raise ContainerError(
                f"container walk ended at {pos}, payload is {len(data)} bytes")
        return cls(resources)

    def rebuild(self) -> bytes:
        if len(self.resources) > 0xFFFF:
            raise ContainerError(
                f"container holds {len(self.resources)} resources, more "
                "than the 65535 the count field can hold")
        for r in self.resources:
            if r.record_size > 0xFFFFFFFF:
                raise ContainerError(
                    f"resource {r.file_id} needs a record of "
                    f"{r.record_size} bytes, more than the record size "
                    "field can hold")
        out = bytearray()
        out += struct.pack("<H", len(self.resources))
        for r in self.resources:
            out += _TOC.pack(r.file_id, r.record_size, r.flags)
        for r in self.resources:
            out += _REC.pack(r.class_hash, len(r.body), len(r.name))
            out += r.name
            out += r.gap
            out += r.body
        return bytes(out)

    def get(self, file_id: int) -> Resource:
        for r in self.resources:
            if r.file_id == file_id:
                return r
        raise ContainerError(f"no resource with file_id {file_id}")

    def replace_body(self, file_id: int, new_body: bytes) -> None:
        """Swap one resource's body. Table sizes are recomputed on
        rebuild, so the new body may be any length."""
        self.get(file_id).body = new_body

    def check_body_headers(self) -> list:
        """File IDs whose body header does not match their record."""
        return [r.file_id for r in self.resources if not r.body_header_ok()]

    @property
    def table_size(self) -> int:
        return 2 + len(self.resources) * _TOC.size


@dataclass
class MergeReport:
    applied: dict = field(default_factory=dict)    # file_id -> winning mod index
    conflicts: list = field(default_factory=list)  # (file_id, [mod indexes], winner)
    added: list = field(default_factory=list)      # (file_id, mod index)
    missing: list = field(default_factory=list)    # (mod index, file_id)
    duplicates: list = field(default_factory=list)  # (origin, file_id); origin
    # is the string "base" for the base container or a mod index


def merge_containers(base: DataContainer, mods: list) -> tuple:
    """Merge modded copies of one container back onto the base.

    mods are alternative versions of the same container, in load
    order. A resource a mod changed (body differs from base) is a
    candidate; when several mods changed the same resource, the
    later mod in load order wins and the clash is reported. A
    resource a mod has that the base lacks is added. A resource a
    mod lacks is left alone and reported, since that mod was most
    likely built against a different base.

    A file_id that appears more than once in the base or in one
    mod is reported in report.duplicates. The first occurrence is
    the one merging uses: in the base it is the reference mods are
    compared against, and in a mod it is that mod's version of the
    resource. Later occurrences in the same container take no part
    in the merge.
    """
    report = MergeReport()
    base_by_id = {}
    for r in base.resources:
        if r.file_id in base_by_id:
            report.duplicates.append(("base", r.file_id))
        else:
            base_by_id[r.file_id] = r
    changes = {}   # file_id -> [(mod index, resource)]
    additions = {}  # file_id -> (mod index, resource)
    for mi, mod in enumerate(mods):
        mod_ids = set()
        for r in mod.resources:
            if r.file_id in mod_ids:
                report.duplicates.append((mi, r.file_id))
                continue
            mod_ids.add(r.file_id)
            b = base_by_id.get(r.file_id)
            if b is None:
                additions[r.file_id] = (mi, r)
            elif r.body != b.body:
                changes.setdefault(r.file_id, []).append((mi, r))
        for fid in base_by_id:
            if fid not in mod_ids:
                report.missing.append((mi, fid))
    merged = []
    for r in base.resources:
        cands = changes.get(r.file_id)
        if not cands:
            merged.append(r)
            continue
        winner_mi, winner = cands[-1]
        report.applied[r.file_id] = winner_mi
        if len(cands) > 1:
            report.conflicts.append(
                (r.file_id, [mi for mi, _ in cands], winner_mi))
        merged.append(Resource(r.file_id, winner.flags, winner.class_hash,
                               winner.name, winner.gap, winner.body))
    for fid, (mi, r) in additions.items():
        report.added.append((fid, mi))
        report.applied[fid] = mi
        merged.append(r)
    return DataContainer(merged), report
