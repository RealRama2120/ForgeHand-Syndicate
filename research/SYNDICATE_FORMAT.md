# Syndicate .forge - research findings (2026-12-30)

Labels: CONFIRMED = seen in a fetched public source (URL given).
INFERRED = reasoned, not proven for Syndicate. UNKNOWN = no evidence found.

## Syndicate file structure (CONFIRMED from live Syndicate mod pages)

- Root install contains `DataPC.forge` (base game). Example: a weapon
  retexture mod instructs: back up `DataPC.forge` in the Syndicate install
  dir, unpack it in AnvilToolkit, drop `.data` files into the extracted
  `DataPC.forge` folder, repack.
  https://www.nexusmods.com/assassinscreedsyndicate/mods/212
- DLC folders hold their own forges, e.g. `dlc_14\DataPC_14_dlc.forge`
  (the most-modded Syndicate forge in the sample: outfit mods replace
  `2185_-_ACVI_CHR_P_JacobFrye.data`, `2228_-_ACVI_CHR_P_EvieFrye.data`,
  `2234_-_ACVI_CHR_U_JacobFrye.data`, `2235_-_ACVI_CHR_U_EvieFrye.data`
  inside it; `ACVI` is Syndicate's internal codename prefix).
  https://www.nexusmods.com/assassinscreedsyndicate/mods/59 and /mods/209
- `dlc_21` contains multiple forges: `DataPC_ACVI_DLC_Asylum.forge`,
  `DataPC_ACVI_DLC_Manor.forge`, `DataPC_ACVI_DLC_Prison.forge`,
  `DataPC_ACVI_London_21_dlc.forge`, `DataPC_WhiteRoom_21_dlc.forge`.
  (Nexus readme) https://file-metadata.nexusmods.com/file/nexus-readmes/2901/106/Readme.txt
- Unpack layout (CONFIRMED): AnvilToolkit extracts to
  `<forge folder>\Extracted\<Name>.forge\` containing numbered
  `NNNN_-_NAME.data` files; mods replace `.data` files, then Repack.
  So the unit of modding is: **.forge → contains .data entries → each .data
  holds resources (build tables, textures, meshes…).**

## AnvilToolkit & Syndicate (CONFIRMED)

- AnvilToolkit (Kamzik123) lists **Assassin's Creed: Syndicate** as
  supported, with unpack/repack of `.forge` and `.data`.
  https://www.nexusmods.com/assassinscreedsyndicate/mods/34/
  Current version seen: **1.3.7** (Nov 9, 2026 changelog).
- Syndicate-specific changelog items prove active Syndicate support:
  1.3.7 "Added Unity and Syndicate custom cloth support"; 1.3.5 "Fixed some
  Syndicate skeleton crashes", "Forge repacker now more closely matches
  original game offsets"; 1.2.1 "Added Syndicate PrefetchingFileInfos
  support (might cause some errors ingame for big Prefetching files)",
  "Fixed Syndicate Texture crashes".
  https://www.nexusmods.com/ghostreconbreakpoint/mods/16?tab=logs
- Toolkit internals relevant to us: it has both **LZO** and **Oodle**
  compression interfaces (1.3.7: "Improved Oodle interface… Improved LZO
  interface and matched more LZO algorithms to the original game ones").
  Which one Syndicate's forges use per block was not stated in public
  text; it was established from real file bytes instead: LZO1X, with
  LZO1X-999 as the compressor (PROVENANCE.md items 13, 15 and 21).
- Still closed-source, GUI-only, license UNKNOWN (carried over from the
  2026-09-30 audit in `anvil-bridge/research/tool-audit.md` §1.1: the
  `Kamzik123/AnvilToolkit` repo 404s; only `AnvilToolkit-Resources`
  (tutorials/wiki) is public). **We cannot bundle, drive, or redistribute
  it.** Our tool must be an independent implementation.

## Open-source / public format references (none is a Syndicate parser)

1. **ACExplorer / pyUbiForge** (gentlegiantJGC) - open Python explorer for
   the **AC Unity** forge format, extract-only, no repack. Unity is
   Syndicate's closest sibling (both AnvilNext, 2014/2015), so its forge
   reader is the best public starting map for Syndicate's container -
   INFERRED transfer, must be verified byte-by-byte on a real Syndicate file.
   https://github.com/gentlegiantJGC/ACExplorer
2. **Ghost Recon Wildlands AnvilNext 2.0 documentation** (Firejumper93) -
   public, detailed `.forge` **reading and writing** spec for Wildlands
   (2017, same engine generation family): container layout, data-file block
   format, the exact LZO variant, a non-standard checksum, multi-resource
   payload directory, and writer constraints (preserve original block-set
   structure and compression byte, replace entries only, address entries by
   file ID not name, pad tail to 0x8000). Its author verified a no-op
   rebuild reproducing all 21 Wildlands forges byte-for-byte. Tooling is
   private; the format knowledge is published. Cross-title transfer to
   Syndicate is INFERRED - the repo itself warns other titles differ.
   https://github.com/Firejumper93/GhostReconWildlands-AnvilNext2.0-Documentation (docs/02-formats.md)
3. **anvil_formats** (Rust crate, docs.rs) - open readers for `.forge`
   versions **26/27 only** (Shaun White Skateboarding 2010, LZO2A blocks;
   Riders Republic, zstd blocks), with index/name tables, Adler-32-checked
   data blocks, and `PrefetchingFileInfos` (one LZO1X block). Syndicate's
   forge version number is 27, read from a real file (PROVENANCE.md item
   10); this crate remains a structural reference, not a parser we use.
   https://docs.rs/anvil-formats/latest/anvil_formats/
4. **AnvilToolkit-Resources** (Kamzik123) - public wiki/tutorials incl.
   "Merging Data Files"; the community hash-name dictionary lives in this
   ecosystem (identifiers in Anvil are CRC32 hashes of names).
   https://github.com/Kamzik123/AnvilToolkit-Resources

## Questions since answered from real Syndicate files

Logged with their evidence in PROVENANCE.md (items 10 to 23):

- Header layout: `scimitar` magic, forge version 27, first data
  header at offset 1050 (item 10).
- Index table (20 byte records) and name table (192 byte records)
  layouts, entry IDs, and payload placement (items 11 and 12).
- Per-block compression is LZO1X, block size 32768, and the stock
  checksum is Adler-32 with both accumulators started at zero;
  the compressor the toolchain used is LZO1X-999 (items 13, 14,
  15 and 21). The four entries one mod repacked use CRC32
  instead (item 16).
- A no-op rebuild is byte-identical: confirmed on the modded
  sample and on two stock files (items 12 and 23). This is
  stronger than AnvilToolkit's own changelog claims for its
  repacker ("more closely matches" original offsets, as of
  1.3.5).
- `PrefetchingFileInfos` is present as the last entry of the
  dlc_14 forge; ForgeHand carries it, and `GlobalMetaFile`,
  through verbatim rather than parsing them (item 12).

Two header fields (u32 values at offsets 20 and 28) still have
no known meaning; the writer carries the header through exactly
as read, so they do not need one (item 17).
