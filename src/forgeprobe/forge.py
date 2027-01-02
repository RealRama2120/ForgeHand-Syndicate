"""Reader and writer for the Syndicate .forge container.

The layout implemented here was read off a real Syndicate file and
cross-checked field by field. Every fact it rests on is logged in
research/PROVENANCE.md (items 10 to 23). If a file does not match the
layout, parsing stops with ForgeError instead of guessing.

Scope: container level. Entries can be listed, verified, extracted
(decompressed) and the container can be rebuilt. Rebuild carries
payload bytes verbatim for entries it does not change, so an unchanged
entry rebuilds byte for byte.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import os
import struct
import sys
import zlib
from dataclasses import dataclass, field
from pathlib import Path

MAGIC = b"scimitar"
BLOCK_MAGIC = 0x1004FA9957FBAA33
BLOCK_SIZE = 32768
ALIGNMENT = 32768
NAME_RECORD = 192
NAME_OFFSET = 44
NAME_CHARS = 128
INDEX_RECORD = 20

_HDR = struct.Struct("<i")          # version field
_OFF = struct.Struct("<q")          # signed 64 bit offsets
_DH1 = struct.Struct("<i4iqiiq")    # first data header, 44 bytes
_DH2 = struct.Struct("<iiqqiiqq")  # section header, 48 bytes
_IDX = struct.Struct("<qqi")        # one index record, 20 bytes
_SET = struct.Struct("<QhBHHI")     # block set header, 19 bytes
_PAIR = struct.Struct("<II")        # block size pair, 8 bytes


class ForgeError(Exception):
    pass


def adler_zero(data: bytes) -> int:
    """Adler-32 with both accumulators starting at zero.

    Derived from zlib.adler32 (which starts at 1): if the standard
    result has parts (b, a) over n bytes, the zero-start result is
    (b - n, a - 1), each taken mod 65521.
    """
    std = zlib.adler32(data) & 0xFFFFFFFF
    a = (std & 0xFFFF) - 1
    b = (std >> 16) - len(data)
    return ((b % 65521) << 16) | (a % 65521)


def crc32(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


_lzo = None

# Handles returned by os.add_dll_directory. The directory a
# handle registered is removed from the DLL search path again
# when the handle is collected, so the handles have to be kept
# for as long as the process may still load the library: a
# registration whose handle is dropped at the end of the
# statement is no registration at all, and the load below then
# fails on exactly the from-source Windows setup (an MSYS2 bin
# folder on PATH) the registration exists for.
_dll_dir_handles = []


def _register_dll_dir(folder) -> None:
    try:
        handle = os.add_dll_directory(folder)
    except OSError:
        return
    if handle is not None:
        _dll_dir_handles.append(handle)

_LZO_CANDIDATES = (
    "liblzo2.so.2",      # Linux
    "liblzo2.so",        # Linux, unversioned
    "liblzo2-2.dll",     # Windows, MSYS2 build
    "lzo2.dll",          # Windows, plain name
    "liblzo2.dll",       # Windows, alternate name
    "liblzo2.dylib",     # macOS
)


def _lzo_lib():
    global _lzo
    if _lzo is None:
        lib = None
        if sys.platform == "win32" and hasattr(os, "add_dll_directory"):
            # Python 3.8 and later do not search PATH for DLLs loaded
            # through ctypes. Register the PATH folders explicitly so
            # an MSYS2-style install (ucrt64 bin on PATH) is found.
            for folder in os.environ.get("PATH", "").split(os.pathsep):
                if folder and os.path.isdir(folder):
                    _register_dll_dir(folder)
            if getattr(sys, "frozen", False):
                for folder in (str(Path(sys.executable).parent),
                               getattr(sys, "_MEIPASS", "")):
                    if folder and os.path.isdir(folder):
                        _register_dll_dir(folder)
        for name in _LZO_CANDIDATES:
            try:
                lib = ctypes.CDLL(name)
                break
            except OSError:
                continue
        if lib is None:
            found = ctypes.util.find_library("lzo2")
            if found:
                try:
                    lib = ctypes.CDLL(found)
                except OSError:
                    lib = None
        if lib is None:
            raise ForgeError("LZO library not found; decompression unavailable")
        # The safe decompressor is bound, never the plain one.
        # The plain lzo1x_decompress trusts the stream it is
        # given: a crafted block can make it read and write past
        # its buffers and take the whole process down (a fuzz
        # pass over mutated streams crashed it on most inputs,
        # and the empty block call crashed it outright). The
        # safe variant has the same signature and bounds-checks
        # every access, reporting a bad stream as an error
        # return instead, which lzo_decompress turns into a
        # ForgeError.
        lib.lzo1x_decompress_safe.argtypes = [
            ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p]
        lib.lzo1x_decompress_safe.restype = ctypes.c_int
        _lzo = lib
    return _lzo


def lzo_decompress(block: bytes, size: int) -> bytes:
    if size <= 0:
        raise ForgeError(
            "LZO decompress asked for a non-positive size")
    lib = _lzo_lib()
    out = ctypes.create_string_buffer(size)
    out_len = ctypes.c_size_t(size)
    rc = lib.lzo1x_decompress_safe(block, len(block), out,
                                   ctypes.byref(out_len), None)
    if rc != 0 or out_len.value != size:
        raise ForgeError(f"LZO decompress failed (rc={rc})")
    return out.raw


def _worth_compressing(usize: int, csize: int) -> bool:
    """Whether the game's toolchain would store a block compressed.

    Read off the sample file: a block is stored compressed only when
    the compressed form is under 90 percent of the raw size. Blocks
    past that line are stored raw, which is why texture entries are
    mostly raw. The boundary is pinned by real blocks on both sides
    (0.899 stored compressed, 0.900 stored raw).
    """
    return csize * 10 < usize * 9


def _lzo999_candidates(platform=None, executable=None, meipass=None,
                       home=None):
    """Ordered places to look for the lzo999 helper program.

    The FORGE_LZO999 environment variable outranks every entry here;
    _lzo999_path handles it. On other platforms the only candidate
    is the development machine default under the home folder. On
    Windows the helper is an exe file, so the folders that can hold
    a bundled or hand-built copy come first, in the same order the
    frozen program's own setup checks them: the folder next to the
    running executable, then the frozen bundle folder. The home
    default is tried with the .exe suffix before the plain name, so
    a helper built by hand on Windows is found as well.
    """
    if platform is None:
        platform = sys.platform
    if home is None:
        home = Path.home()
    default = home / "workspace" / "tools" / "lzo999" / "lzo999"
    if platform != "win32":
        return [default]
    if executable is None:
        executable = sys.executable
    if meipass is None:
        meipass = getattr(sys, "_MEIPASS", None)
    candidates = [Path(executable).parent / "lzo999.exe"]
    if meipass:
        candidates.append(Path(meipass) / "lzo999.exe")
    candidates.append(Path(str(default) + ".exe"))
    candidates.append(default)
    return candidates


def _lzo999_path():
    env = os.environ.get("FORGE_LZO999")
    if env:
        return env
    for candidate in _lzo999_candidates():
        if candidate.exists():
            return str(candidate)
    return None


# Upper bound on one helper run, in seconds. A real batch of blocks
# finishes in well under a minute even on a slow machine; the limit
# exists so a wedged helper cannot hang a rebuild forever.
_LZO_HELPER_TIMEOUT = 600


def lzo_compress_blocks(blocks) -> list:
    """Compress a batch of blocks with LZO1X-999 when the helper
    program is available, else fall back to LZO1X-1 per block.

    LZO1X-999 is the compressor the game's toolchain used: on the
    sample file it reproduces the stored bytes of every compressed
    stock block tried (98 of 98 across five entries). The helper is a
    small C program around the system LZO library; the ctypes route
    into the same library's 999 function crashes, so it is not used.

    The helper speaks a framed protocol on its stdin and stdout:
    repeated u32le size plus bytes, ended by a zero size. A zero
    length block in the batch would read as that terminator, so it
    is refused here. The reply is validated frame by frame: every
    frame size must fit in the output that remains, the block count
    must match the batch, and the output must be consumed exactly.
    Any mismatch raises ForgeError.
    """
    blocks = list(blocks)
    for b in blocks:
        if len(b) == 0:
            raise ForgeError(
                "cannot compress a zero length block: it would read "
                "as the end of the helper input")
    helper = _lzo999_path()
    if helper:
        import subprocess
        if not os.path.isfile(helper) or not os.access(helper, os.X_OK):
            raise ForgeError(
                f"LZO helper not found or not executable: {helper}")
        inp = bytearray()
        for b in blocks:
            inp += struct.pack("<I", len(b))
            inp += b
        inp += struct.pack("<I", 0)
        try:
            proc = subprocess.run([helper], input=bytes(inp),
                                  capture_output=True,
                                  timeout=_LZO_HELPER_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise ForgeError(
                f"LZO helper did not finish within "
                f"{_LZO_HELPER_TIMEOUT} seconds") from None
        except OSError as e:
            raise ForgeError(f"LZO helper could not be run: {e}") from e
        if proc.returncode != 0:
            raise ForgeError(
                f"LZO helper failed: {proc.stderr[:200]!r}")
        out = []
        pos = 0
        total = len(proc.stdout)
        for _ in blocks:
            if pos + 4 > total:
                raise ForgeError(
                    "LZO helper output ended before all blocks "
                    "were returned")
            n = struct.unpack_from("<I", proc.stdout, pos)[0]
            pos += 4
            if n > total - pos:
                raise ForgeError(
                    "LZO helper returned a block larger than the "
                    "output that remains")
            out.append(proc.stdout[pos:pos + n])
            pos += n
        if pos != total:
            raise ForgeError(
                "LZO helper returned more output than the batch "
                "asked for")
        return out
    return [lzo_compress(b) for b in blocks]


def lzo_compress(data: bytes) -> bytes:
    """Compress one block with LZO1X-1.

    Fallback only. The batch path above is preferred: its output
    matches the game's compressor byte for byte.
    """
    lib = _lzo_lib()
    if not hasattr(lib, "lzo1x_1_compress"):
        raise ForgeError("LZO compressor not available")
    lib.lzo1x_1_compress.argtypes = [
        ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p,
        ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p]
    lib.lzo1x_1_compress.restype = ctypes.c_int
    out = ctypes.create_string_buffer(len(data) + len(data) // 16 + 67)
    out_len = ctypes.c_size_t(len(out))
    work = ctypes.create_string_buffer(1 << 18)
    rc = lib.lzo1x_1_compress(data, len(data), out,
                              ctypes.byref(out_len), work)
    if rc != 0:
        raise ForgeError(f"LZO compress failed (rc={rc})")
    return out.raw[:out_len.value]


@dataclass
class Entry:
    number: int
    offset: int
    file_id: int
    size: int
    name: str


@dataclass
class BlockSet:
    version: int
    compression: int
    blocks: list  # list of (uncompressed_size, stored bytes, checksum)


@dataclass
class Forge:
    path: Path
    version: int
    header_dh_at: int = 0
    index_at: int = 0
    name_table_at: int = 0
    entries: list = field(default_factory=list)
    # raw pieces the writer needs, kept exactly as read
    _raw_header: bytes = b""
    _dh1_fields: tuple = ()
    _dh2_fields: tuple = ()
    _name_records: list = field(default_factory=list)
    _gap: bytes = b""

    # ---------- reading ----------

    @classmethod
    def open(cls, path) -> "Forge":
        """Open and validate a forge file.

        Every offset and count read from the file is checked against
        the real file size before it is trusted, and every entry is
        checked to lie inside the file. A file that fails any check
        is refused with ForgeError; this method never surfaces an
        OSError or a struct.error and never reads the whole file
        into memory.
        """
        p = Path(path)
        try:
            file_size = p.stat().st_size
            with p.open("rb") as f:
                head = f.read(21)
                if len(head) < 21 or head[:8] != MAGIC:
                    raise ForgeError("not a forge file (bad magic)")
                version = _HDR.unpack_from(head, 9)[0]
                if version != 27:
                    raise ForgeError(
                        f"unsupported forge version {version}: "
                        f"this build reads version 27 files")
                dh_at = _OFF.unpack_from(head, 13)[0]
                if dh_at < 21 or dh_at + _DH1.size > file_size:
                    raise ForgeError(
                        "first data header offset out of range")
                f.seek(dh_at)
                raw_dh1 = f.read(_DH1.size)
                if len(raw_dh1) < _DH1.size:
                    raise ForgeError("first data header truncated")
                dh1 = _DH1.unpack(raw_dh1)
                count = dh1[0]
                sec_at = dh1[8]
                # The entry count sizes both tables. A count whose
                # tables cannot fit inside the file is refused here,
                # before any table sized read is attempted.
                if count < 0 or count * INDEX_RECORD > file_size or \
                        count * NAME_RECORD > file_size:
                    raise ForgeError("entry count out of range")
                if sec_at < 0 or sec_at + _DH2.size > file_size:
                    raise ForgeError("section header offset out of range")
                f.seek(sec_at)
                sec = f.read(_DH2.size)
                if len(sec) < _DH2.size:
                    raise ForgeError("section header truncated")
                dh2 = _DH2.unpack(sec)
                (icount, _u, idx_at, next_sec, istart, iend,
                 name_at, _endmark) = dh2
                # The end field holds count minus one in the repacked
                # sample and the full count in stock files (provenance
                # item 23). Both forms describe the same table.
                if icount != count or istart != 0 or \
                        iend not in (count - 1, count):
                    raise ForgeError("entry count mismatch between headers")
                if next_sec != -1:
                    raise ForgeError("multi-section forge not handled yet")
                if idx_at < 0 or \
                        idx_at + INDEX_RECORD * count > file_size:
                    raise ForgeError("index table offset out of range")
                if name_at < 0 or \
                        name_at + NAME_RECORD * count > file_size:
                    raise ForgeError("name table offset out of range")
                f.seek(idx_at)
                raw_idx = f.read(INDEX_RECORD * count)
                if len(raw_idx) < INDEX_RECORD * count:
                    raise ForgeError("index table truncated")
                f.seek(name_at)
                raw_names = f.read(NAME_RECORD * count)
                if len(raw_names) < NAME_RECORD * count:
                    raise ForgeError("name table truncated")
                entries = []
                records = []
                for i in range(count):
                    off, fid, size = _IDX.unpack_from(
                        raw_idx, i * INDEX_RECORD)
                    if size < 0:
                        raise ForgeError(f"entry {i} has a negative size")
                    if off < 0 or off + size > file_size:
                        raise ForgeError(
                            f"entry {i} lies outside the file")
                    rec = raw_names[i * NAME_RECORD:(i + 1) * NAME_RECORD]
                    nsize = struct.unpack_from("<i", rec, 0)[0]
                    if nsize != size:
                        raise ForgeError(
                            f"name record size mismatch on entry {i}")
                    raw_name = rec[NAME_OFFSET:NAME_OFFSET + NAME_CHARS]
                    name = raw_name.split(b"\x00")[0].decode(
                        "utf-8", "replace")
                    entries.append(Entry(i, off, fid, size, name))
                    records.append(rec)
                gap_at = name_at + NAME_RECORD * count
                if entries and entries[0].offset < gap_at:
                    raise ForgeError(
                        "first entry starts inside the name table")
                f.seek(gap_at)
                gap = f.read(entries[0].offset - gap_at) if entries else b""
                f.seek(0)
                raw_header = f.read(dh_at)
        except ForgeError:
            raise
        except (OSError, struct.error) as e:
            raise ForgeError(f"cannot read forge file: {e}") from e
        return cls(path=p, version=version, header_dh_at=dh_at,
                   index_at=idx_at, name_table_at=name_at,
                   entries=entries,
                   _raw_header=raw_header,
                   _dh1_fields=dh1, _dh2_fields=dh2,
                   _name_records=records, _gap=gap)

    def _read_at(self, offset: int, size: int) -> bytes:
        if offset < 0 or size < 0:
            raise ForgeError("negative read inside forge")
        with self.path.open("rb") as f:
            f.seek(offset)
            data = f.read(size)
        if len(data) != size:
            raise ForgeError("short read inside forge")
        return data

    def payload_bytes(self, entry: Entry) -> bytes:
        return self._read_at(entry.offset, entry.size)

    # ---------- payload layer ----------

    def block_sets(self, entry: Entry):
        """Yield (BlockSet, trailer) walking one entry payload.

        Stock entries are a run of block sets that ends exactly at the
        entry end. Repacked entries may carry a short trailer after the
        last set; it is returned instead of being treated as a set.
        Entry 0 (GlobalMetaFile) has no block sets at all.
        """
        data = self.payload_bytes(entry)
        pos = 0
        sets = []
        trailer = b""
        while pos < len(data):
            set_start = pos
            if pos + _SET.size > len(data) or \
                    _SET.unpack_from(data, pos)[0] != BLOCK_MAGIC:
                trailer = data[pos:]
                break
            _magic, ver, comp, mbs, mbs2, bcount = _SET.unpack_from(data, pos)
            pos += _SET.size
            # A set whose block table or blocks run past the end of the
            # payload is not a block set at all. PrefetchingFileInfos
            # carries the block magic but not this layout, so the whole
            # payload falls back to being carried as a trailer.
            overrun = pos + bcount * _PAIR.size > len(data)
            pairs = []
            blocks = []
            if not overrun:
                for _ in range(bcount):
                    pairs.append(_PAIR.unpack_from(data, pos))
                    pos += _PAIR.size
                for usize, csize in pairs:
                    if pos + 4 + csize > len(data):
                        overrun = True
                        break
                    checksum = struct.unpack_from("<I", data, pos)[0]
                    pos += 4
                    blocks.append((usize, data[pos:pos + csize], checksum))
                    pos += csize
            if overrun:
                trailer = data[set_start:]
                pos = set_start
                break
            sets.append(BlockSet(ver, comp, blocks))
        return sets, trailer

    @staticmethod
    def checksum_kind(blocks) -> str:
        """Which checksum a set of blocks uses: adler0, crc32, or bad.

        Every block in the set is checked. The kind is returned only
        when all blocks agree on it; a block that matches neither
        checksum, or a set mixing the two kinds, is bad.
        """
        kind = None
        for _usize, stored, checksum in blocks:
            if adler_zero(stored) == checksum:
                this = "adler0"
            elif crc32(stored) == checksum:
                this = "crc32"
            else:
                return "bad"
            if kind is None:
                kind = this
            elif kind != this:
                return "bad"
        return kind if kind is not None else "bad"

    def verify_entry(self, entry: Entry) -> str:
        """Walk one entry and report its state in one word.

        stock: block sets, stock checksum, ends exactly.
        repacked: block sets, CRC32 checksum, ends exactly.
        repacked-trailer: like repacked, plus a trailer after the sets.
        special: no block sets (for example GlobalMetaFile).
        broken: anything else.
        """
        sets, trailer = self.block_sets(entry)
        if not sets:
            return "special"
        kinds = {self.checksum_kind(s.blocks) for s in sets}
        if kinds == {"adler0"}:
            return "stock" if not trailer else "broken"
        if kinds == {"crc32"}:
            return "repacked-trailer" if trailer else "repacked"
        return "broken"

    def extract_entry(self, entry: Entry) -> bytes:
        """Decompressed payload of one entry (trailer not included).

        The uncompressed size the block tables claim is checked
        against the entry's stored size before anything is
        decompressed: a claim wildly out of proportion to the stored
        bytes (over 100 times the stored size, plus slack) means the
        payload is not what its tables say, and allocating for it
        could exhaust memory on a crafted file. Each single block is
        checked as well: a block in this format holds at most
        BLOCK_SIZE raw bytes, so a larger claim is refused on its
        own, before the entry level backstop is even consulted.
        """
        sets, _trailer = self.block_sets(entry)
        claimed = sum(u for s in sets for u, _b, _c in s.blocks)
        limit = entry.size * 100 + (1 << 20)
        if claimed > limit:
            raise ForgeError(
                f"entry {entry.number}: claimed decompressed size "
                f"{claimed} is out of proportion to its stored size "
                f"{entry.size}")
        out = bytearray()
        for s in sets:
            if s.compression != 1:
                raise ForgeError(
                    f"entry {entry.number}: compression byte {s.compression} "
                    "not handled")
            for usize, stored, _checksum in s.blocks:
                if usize > BLOCK_SIZE:
                    raise ForgeError(
                        f"entry {entry.number}: a block claims "
                        f"{usize} uncompressed bytes, over the "
                        f"{BLOCK_SIZE} byte block limit of the "
                        f"format")
                if len(stored) == usize:
                    out += stored
                else:
                    out += lzo_decompress(stored, usize)
        return bytes(out)

    def repack_entry(self, entry: Entry, decompressed: bytes) -> bytes:
        """Build a new stored payload for one entry.

        The original set structure is kept: same number of sets, same
        block split by uncompressed size, same compression byte. Only
        the block bytes and checksums are new. Stock checksums are
        used, so a repacked entry reads as stock afterwards.
        """
        sets, _trailer = self.block_sets(entry)
        if not sets:
            raise ForgeError(f"entry {entry.number} has no block sets")
        want = sum(u for s in sets for u, _b, _c in s.blocks)
        if len(decompressed) != want:
            raise ForgeError(
                f"entry {entry.number}: replacement is {len(decompressed)} "
                f"bytes, original payload is {want}")
        chunks = []
        pos = 0
        layout = []
        for s in sets:
            sizes = [u for u, _b, _c in s.blocks]
            layout.append((s, sizes))
            for usize in sizes:
                chunks.append(decompressed[pos:pos + usize])
                pos += usize
        compressed = lzo_compress_blocks([c for c in chunks if c])
        it = iter(compressed)
        out = bytearray()
        for s, sizes in layout:
            out += _SET.pack(BLOCK_MAGIC, s.version, s.compression,
                             BLOCK_SIZE, BLOCK_SIZE, len(sizes))
            stored_blocks = []
            for usize in sizes:
                chunk = chunks.pop(0)
                stored = next(it) if chunk else b""
                if not _worth_compressing(usize, len(stored)):
                    stored = chunk
                stored_blocks.append(stored)
                out += _PAIR.pack(usize, len(stored))
            for stored in stored_blocks:
                out += struct.pack("<I", adler_zero(stored))
                out += stored
        return bytes(out)

    @staticmethod
    def build_payload(decompressed: bytes) -> bytes:
        """Build a stored payload from decompressed bytes of any size.

        Uses the standard two set shape seen across the sample: the
        first set holds exactly the resource container's table (its
        size is read from the table itself), and the second set holds
        the rest in 32768 byte blocks. Blocks that do not compress
        below their raw size are stored raw. Stock checksums are used.
        """
        if len(decompressed) < 2:
            raise ForgeError("payload too small to hold a container table")
        count = struct.unpack_from("<H", decompressed, 0)[0]
        head_size = 2 + count * 14
        if head_size > len(decompressed):
            raise ForgeError("container table size out of range")
        parts = [decompressed[:head_size], decompressed[head_size:]]
        chunk_sets = []
        flat = []
        for part in parts:
            blocks = [part[i:i + BLOCK_SIZE]
                      for i in range(0, len(part), BLOCK_SIZE)] or [b""]
            chunk_sets.append(blocks)
            flat.extend(blocks)
        compressed = lzo_compress_blocks([b for b in flat if b])
        it = iter(compressed)
        out = bytearray()
        for blocks in chunk_sets:
            stored_blocks = []
            for chunk in blocks:
                stored = next(it) if chunk else b""
                if not _worth_compressing(len(chunk), len(stored)):
                    stored = chunk
                stored_blocks.append(stored)
            out += _SET.pack(BLOCK_MAGIC, 2, 1, BLOCK_SIZE, BLOCK_SIZE,
                             len(blocks))
            for chunk, stored in zip(blocks, stored_blocks):
                out += _PAIR.pack(len(chunk), len(stored))
            for stored in stored_blocks:
                out += struct.pack("<I", adler_zero(stored))
                out += stored
        return bytes(out)

    # ---------- writing ----------

    def rebuild(self, out_path, replacements=None):
        """Write a new forge with the same layout as this one.

        replacements maps entry numbers to new stored payload bytes
        (already in block set form). Entries not replaced keep their
        original payload bytes, so a rebuild with no replacements
        reproduces this file byte for byte. The header region (every
        byte before the first payload) is copied exactly as read and
        only the entry offsets and sizes inside it are patched, so
        layout differences between stock files and repacked files
        (provenance item 23) survive a rebuild untouched.

        The output is streamed: the header is written first, then
        each payload in turn, copying unchanged payloads from the
        source file in chunks, so a rebuild of a large forge does
        not hold every payload in memory at once. The file is
        written to a temporary name in the same folder and renamed
        over the target only when it is complete, so a failed
        rebuild never leaves a partial forge at the target path.
        Refusals (the forge has no entries, the target is the input
        file itself, a replacement names an entry that does not
        exist, a replacement is too large for the signed size
        field) are raised before anything is written.
        """
        replacements = replacements or {}
        if not self.entries:
            raise ForgeError(
                "forge has no entries; refusing to rebuild it")
        known = {e.number for e in self.entries}
        unknown = sorted(n for n in replacements if n not in known)
        if unknown:
            raise ForgeError(
                f"replacement given for entries that do not exist: "
                f"{unknown}")
        sizes = []
        for e in self.entries:
            if e.number in replacements:
                n = len(replacements[e.number])
                if n > 0x7FFFFFFF:
                    raise ForgeError(
                        f"replacement for entry {e.number} is "
                        f"{n} bytes, too large for the forge size "
                        f"field")
                sizes.append(n)
            else:
                sizes.append(e.size)
        out_path = Path(out_path)
        if out_path.resolve() == self.path.resolve():
            raise ForgeError(
                "rebuild output is the input file; refusing to "
                "overwrite it")
        first_payload = self.entries[0].offset if self.entries else 0
        offsets = []
        pos = first_payload
        for n in sizes:
            offsets.append(pos)
            pos += n
        padding = (-pos) % ALIGNMENT

        header = bytearray(self._read_at(0, first_payload))
        for e, n, off in zip(self.entries, sizes, offsets):
            struct.pack_into("<qqi", header,
                             self.index_at + e.number * INDEX_RECORD,
                             off, e.file_id, n)
            struct.pack_into("<i", header,
                             self.name_table_at + e.number * NAME_RECORD,
                             n)
        tmp_path = out_path.parent / (out_path.name + ".tmp")
        try:
            with tmp_path.open("wb") as out, self.path.open("rb") as src:
                out.write(header)
                for e in self.entries:
                    if e.number in replacements:
                        out.write(replacements[e.number])
                        continue
                    src.seek(e.offset)
                    remaining = e.size
                    while remaining:
                        chunk = src.read(min(1 << 20, remaining))
                        if not chunk:
                            raise ForgeError("short read inside forge")
                        out.write(chunk)
                        remaining -= len(chunk)
                out.write(b"\x00" * padding)
            os.replace(tmp_path, out_path)
        except BaseException:
            try:
                tmp_path.unlink()
            except OSError:
                pass
            raise
        return out_path
