"""Read-only probe of a .forge file.

Opens the file read-only and streams it for SHA-256, so big files are
fine. Reports generic facts only. Header words are raw values, not
parsed format fields, until the format is verified on a real file.
"""
from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass, field
from pathlib import Path

HEADER_WINDOW = 256          # bytes dumped from the start
TAIL_WINDOW = 64             # bytes dumped from the end
CHUNK = 1024 * 1024


class ProbeError(Exception):
    pass


@dataclass
class ProbeResult:
    path: str
    size: int
    sha256: str
    header_hex: str                       # first HEADER_WINDOW bytes (or fewer)
    header_ascii: str                     # printable rendering of the same
    tail_hex: str
    u32le_header: list[int] = field(default_factory=list)  # first 16 u32 LE words
    u32be_header: list[int] = field(default_factory=list)
    looks_empty: bool = False

    def to_dict(self):
        return {
            "path": self.path, "size": self.size, "sha256": self.sha256,
            "header_hex": self.header_hex, "header_ascii": self.header_ascii,
            "tail_hex": self.tail_hex,
            "u32le_header_first16": self.u32le_header,
            "u32be_header_first16": self.u32be_header,
            "looks_empty": self.looks_empty,
            "format_claim": "NONE - generic facts only; Syndicate .forge "
                            "internals are not parsed or claimed by this tool",
        }


def _ascii(data: bytes) -> str:
    return "".join(chr(b) if 32 <= b < 127 else "." for b in data)


def probe(path: str | Path) -> ProbeResult:
    p = Path(path)
    if not p.exists():
        raise ProbeError(f"file not found: {p}")
    if not p.is_file():
        raise ProbeError(f"not a regular file: {p}")
    size = p.stat().st_size
    h = hashlib.sha256()
    header = b""
    with p.open("rb") as f:               # read-only
        first = True
        while True:
            chunk = f.read(CHUNK)
            if not chunk:
                break
            if first:
                header = chunk[:HEADER_WINDOW]
                first = False
            h.update(chunk)
        if size:
            f.seek(max(0, size - TAIL_WINDOW))
            tail = f.read(TAIL_WINDOW)
        else:
            tail = b""
    words = min(len(header) // 4, 16)
    return ProbeResult(
        path=str(p), size=size, sha256=h.hexdigest(),
        header_hex=header.hex(" "), header_ascii=_ascii(header),
        tail_hex=tail.hex(" "),
        u32le_header=list(struct.unpack_from(f"<{words}I", header)) if words else [],
        u32be_header=list(struct.unpack_from(f">{words}I", header)) if words else [],
        looks_empty=(size == 0),
    )
