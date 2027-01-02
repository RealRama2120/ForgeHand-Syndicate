# Provenance log

Format facts taken from public sources, and where each one is used.
Rules are in `docs/CLEAN_ROOM.md`. Short version: facts only, no code,
and a fact that is not logged here does not go into the code.

The facts below are implemented: `src/forgeprobe/forge.py` reads
and writes the container, `src/forgeprobe/container.py` handles
the resource containers inside payloads, and the handler in
`src/forgehand/` builds on both. (The probe in
`src/forgeprobe/probe.py` is a separate generic file reporter:
size, SHA-256, raw header and tail bytes.)

## Facts from public sources

1. Syndicate install layout: root `DataPC.forge`; DLC forges in their own
   folders, for example `dlc_14\DataPC_14_dlc.forge`. The `dlc_21` folder
   holds five named forges.
   Sources: Nexus mod pages
   https://www.nexusmods.com/assassinscreedsyndicate/mods/212 ,
   /mods/59 and /mods/209 for the same game, and a Nexus-hosted readme at
   https://file-metadata.nexusmods.com/file/nexus-readmes/2901/106/Readme.txt
   Used in: `research/SYNDICATE_FORMAT.md`, `docs/PLAN.md`, and the
   handler's forge discovery, which covers every .forge file in the
   game folder.

2. Entry names inside `DataPC_14_dlc.forge` include
   `2185_-_ACVI_CHR_P_JacobFrye.data`, `2228_-_ACVI_CHR_P_EvieFrye.data`,
   `2234_-_ACVI_CHR_U_JacobFrye.data` and
   `2235_-_ACVI_CHR_U_EvieFrye.data`. `ACVI` is the game's internal
   codename prefix.
   Sources: Nexus mod 59 and mod 209 pages, as above.
   Used in: the handler's payload routing, which matches these
   numbered .data names to forge entries.

3. Unpack layout used by the community: an extracted forge is a folder of
   numbered `NNNN_-_NAME.data` files, mods replace those files, then the
   forge is repacked. So the modding unit is forge, then `.data` entry,
   then resources inside the entry.
   Sources: Nexus Syndicate mod pages, as above.
   Used in: the handler's payload handling, which takes loose .data
   payloads and repacks them into the forge at launch.

4. AnvilToolkit supports Syndicate unpack and repack. Its changelog
   (v1.3.7, Nov 2026, and earlier) lists Syndicate fixes for skeletons,
   textures, cloth and `PrefetchingFileInfos`, and says the toolkit has
   both LZO and Oodle compression code.
   Sources: https://www.nexusmods.com/assassinscreedsyndicate/mods/34/
   and https://www.nexusmods.com/ghostreconbreakpoint/mods/16?tab=logs
   Used in: research notes only. The open question that came from it,
   which compression Syndicate uses per block, was answered from real
   file bytes, not from the toolkit: items 13, 15 and 21. No toolkit
   code seen or used; the program is closed-source.

5. ACExplorer is an open Python reader for the Assassin's Creed Unity
   forge format, extract only, no repack.
   Source: https://github.com/gentlegiantJGC/ACExplorer
   Used in: nothing. It was a candidate hypothesis for the header
   check (does Syndicate match the Unity layout, yes or no); the
   layout was instead read from a real file and logged as observed in
   items 10 to 12. Its code has not been copied or ported. If a layout
   fact from it is ever used, it gets its own line here first.

6. A public document describes the Ghost Recon Wildlands `.forge`
   format in detail: an LZO variant, a non-standard checksum, and writer
   rules (keep the original block-set structure, replace entries only,
   address entries by file ID, pad the tail to 0x8000).
   Source: https://github.com/Firejumper93/GhostReconWildlands-AnvilNext2.0-Documentation
   Used in: nothing directly. Wildlands facts, logged as a hypothesis
   for Syndicate and not assumed to transfer; each one was checked
   against real Syndicate bytes, and what held and what differed is
   recorded in items 10 to 15. No code used (the author's tooling is
   private in any case).

7. The Rust `anvil_formats` crate documents readers for `.forge`
   versions 26 and 27 only, with Adler-32 checked data blocks and a
   `PrefetchingFileInfos` block.
   Source: https://docs.rs/anvil-formats/latest/anvil_formats/
   Used in: nothing. Syndicate's forge version is 27 (item 10).
   Structural reference only.

8. Community name lookups for Anvil files use CRC32 hashes of names, and
   a hash-name dictionary is kept with the AnvilToolkit resources.
   Source: https://github.com/Kamzik123/AnvilToolkit-Resources
   Used in: research notes only. Not in code.

9. Seen during the GitHub sample hunt, 2026-12-30, and **not used**:
   `grm2ngo/acs-anvil-research` (MIT) describes its own synthetic forge
   layout in the header of `tools/forge_synth.py` (magic word, a version
   number, header offsets). That is another project's write-up of the
   format, read only to judge whether the repo held a sample file. It
   did not. None of its values have been adopted here. Syndicate's
   header values were read off a real file and logged as observed in
   items 10 to 12. Repo: https://github.com/grm2ngo/acs-anvil-research

## Facts observed by us from real files

All of the following were read from the mod 59 sample
`samples/DataPC_14_dlc.forge` (SHA-256
5125b98a09221a355e9e1b5185a83b39374564c76e47bd451f1a01ea0894ef70)
on 2026-12-30, in this workspace, with our own analysis scripts.
These are implemented in `src/forgeprobe/forge.py` and
`src/forgeprobe/container.py`, as the items note.

10. Container header: 8 bytes `scimitar`, 1 zero byte, little endian
    i32 value 27 at offset 9, little endian i64 value 1050 at offset 13
    pointing at the first data header. The layout matches the Wildlands
    document in item 6 field for field at container level (its
    OffsetToDataHeader, DataHeader1 and DataHeader2 shapes), which is
    what item 6 was logged as a hypothesis for. Two Syndicate
    differences from that document are recorded in items 13 and 14.
11. First data header at 1050 (44 bytes): entry count 2262, a max files
    value of 5000, and an i64 offset 1094 to the single index section.
    Index section header at 1094 (48 bytes): index table at 1142, next
    section offset -1 (only one section), index range 0 to 2261, name
    table at 46382, and the value 480686, which is exactly where the
    name table ends.
12. Index table: 2262 entries of 20 bytes each (i64 payload offset,
    i64 file ID, i32 stored size). Name table: 2262 records of 192
    bytes, name at record offset 44, and every name record's size
    field equals its index entry's size. Payloads are contiguous in
    index order starting at offset 1360686 (a gap of 880000 bytes
    after the name table), IDs are unique, the last payload ends at
    1493979544, and the file is padded with zeros to a multiple of
    32768. Entry 0 is `GlobalMetaFile` (no block magic, as item 6's
    source also describes) and entry 2261 is `PrefetchingFileInfos`.
    Entries 2185, 2228, 2234 and 2235 are named
    `ACVI_CHR_P_JacobFrye`, `ACVI_CHR_P_EvieFrye`,
    `ACVI_CHR_U_JacobFrye` and `ACVI_CHR_U_EvieFrye`, matching the
    `.data` filenames on the mod's public page (item 2).
13. Payload block sets: magic u64 0x1004FA9957FBAA33, version i16
    value 2 (the Wildlands document says 1, so this differs), compression
    byte 1, max block size 32768. Block table pairs are i32
    uncompressed and compressed sizes (the Wildlands document uses u16
    pairs for its title, so this also differs). Each stored block is
    followed in the table order and preceded by a u32 checksum.
    Walking this layout consumes stock entries byte exactly: tested on
    named entries and on 60 random entries with zero failures, plus a
    first block check on every entry from 1 to 2260.
14. Stock block checksum is Adler-32 with both accumulators started at
    zero, over the stored block bytes, exactly as item 6's source
    describes for its title. Verified against the stored checksums.
15. Compression is LZO1X: decompressing a stored block of entry 1 with
    the system LZO library (lzo1x_decompress) returned success and
    exactly 32768 bytes, and the output contains that entry's own name,
    as the multi-resource container layout in item 6's source predicts.
17. The file header carries two more nonzero fields past the version
    and the data header offset: u32 value 4096 at byte offset 20 and
    u32 value 256 at byte offset 28. Their meaning is not known. The
    writer in `src/forgeprobe/forge.py` carries the header through
    exactly as read instead of synthesizing it. A rebuild that zeroed
    those two fields differed from the original in exactly those two
    bytes, which is how their presence was pinned down. Their meaning
    does not need to be known for the format to be read or written:
    the header goes through untouched.
18. Inside a decompressed payload, the resource container table of
    contents (u16 count, then 14 byte records of file ID, record size
    and flags, per item 6's source) walks exactly to the end of the
    payload on every payload tried, including entries 2185, 2228,
    2234 and 2235 (357, 344, 140 and 127 resources). Record names and
    sizes read cleanly.
19. Resource body header, decoded from real payloads on 2026-12-30
    and verified on every record of the entries listed in item 18: a
    body starts with one byte of value 1, then the resource's file ID
    as u64, then the record's class hash as u32 (13 bytes total). It
    differs from the shape item 6's source describes for its title.
    Implemented in `src/forgeprobe/container.py`, which parses a
    container, rebuilds it byte for byte, and replaces a single
    resource body at a new size with all table sizes recomputed.
20. Payload set shape, verified on 46 sampled entries: exactly two
    block sets per entry. The first set's uncompressed size equals
    the container table size (2 + 14 per resource); the second set
    holds the rest in 32768 byte blocks except the last. Implemented
    as `Forge.build_payload`, which packs a container of any size
    into that shape.
21. Compressor identity, found 2026-12-30: the game's toolchain used
    LZO1X-999. Recompressing decompressed stock blocks with
    `lzo1x_999_compress` from the system LZO library reproduces the
    stored bytes exactly (98 of 98 compressed blocks across five
    entries in the first test). The Python ctypes route into that
    function crashes; a small C helper (tools/lzo999.c in this repo)
    around the same library works and is what the code calls.
22. Raw storage rule, found 2026-12-30: a block is stored compressed
    only when its compressed size is under 90 percent of its raw
    size; otherwise it is stored raw. The boundary is pinned by real
    blocks on both sides (a block at 0.899 of raw stored compressed,
    blocks at 0.900 stored raw). This is why texture entries are
    mostly raw. With items 21 and 22 together, a full decompress and
    repack of a stock entry reproduces its stored payload; the
    whole-file run over all stock entries is recorded in STATUS.md.

16. Exactly four entries in the whole file use CRC32 block checksums
    instead of the stock checksum: entries 2185, 2228, 2234 and 2235,
    the four outfit files the mod changes. Every block in those entries
    checks out under CRC32, and each of the four ends with a short
    trailer (210 to 219 bytes) that the stock entries do not have. The
    trailer ends in plain text: `File created using AnvilToolkit
    v1.2.4` and a date, `01/10/2022 18.57.38`. So the four entries the
    author repacked carry his tool's checksum choice and watermark,
    and the other 2258 entries are stock Ubisoft bytes.

23. Stock header differences, measured on 2026-12-31 on two stock
    files (the vanilla dlc_14 forge and the root forge from a stock
    install) against the repacked sample: the index section end
    field holds the full entry count (2262 and 2183) instead of
    count minus one; the index table carries one extra all zero
    record after the last entry, so the name table starts 20 bytes
    later; the name table carries one extra all zero record too,
    and the section header end value points past it. The repacked
    sample holds count minus one and no extra records. The reader
    accepts both end values. The writer copies the whole header
    region exactly as read and patches only the entry offsets and
    sizes inside it, so both layouts rebuild byte for byte; that
    was confirmed on all three real files on 2026-12-31.

## Code origin statement

All code in `src/` and `tests/` was written for this project, in this
workspace, in the Dec 30, 2026 session. Audit notes are in
`docs/CLEAN_ROOM.md`.
