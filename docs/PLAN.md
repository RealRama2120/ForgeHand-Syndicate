# Design

## Scope rule: one game per release

Each release covers one game only. The Syndicate release only
detects, reads, and modifies *Assassin's Creed Syndicate*. It does
not scan for other Anvil games, and its name and documentation say
Syndicate and nothing else. The Unity and Odyssey releases will be
separate builds on the same rule. Multi-game tools that list every
installed Anvil title are a source of user confusion, and this
project does not copy that approach.

## What the handler does

- Runs at game launch, and only then. Install is putting
  the ForgeHand program folder and a small proxy file,
  dxgi.dll, into the game folder, by hand or by a Vortex
  deploy. There is no setup step: the handler readies
  itself on the first launch. At each launch the game's
  own loading of that file runs the mod sync first, and
  the game starts only when the sync succeeds. The sync
  checks the mods folder and rebuilds or restores only if
  the mod set changed since the last launch. If the
  ForgeHand program has been deleted, the same file removes
  ForgeHand in two stages at the next launches: at the first
  it puts the original forges back from their hash checked
  backups, and at a second launch with the program still
  missing it deletes ForgeHand's own files (the user's mod
  files are kept) and renames itself out of the way. The
  plain game starts either way. Nothing runs in the
  background between launches.
- Builds merged `.forge` files from your original game files
  plus the current mod set, at resource level, in load order.
  Every forge in the game folder is covered; each payload is
  routed to the forge that holds its entry, and a payload that
  matches no forge, or more than one, is refused with the
  reason logged.
- Swaps the built forge in, keeping a hash-pinned backup of the
  original and a journal of what it did.
- Rebuilds when the mod set changes. When the last forge mod goes
  away, it restores the original file and verifies it by hash.

## Design rules

- **No GUI.** Install it once and forget it. The only output is a
  plain-language log file.
- **Automatic.** No manual unpack, repack, or file copying steps.
- **Reversible.** Removal restores the vanilla file byte for byte.
- **Fail safe.** If a mod cannot be applied, the failure is per
  forge: forges already rebuilt stay rebuilt, the failing forge is
  left unchanged, the game does not start, and the log says why,
  in plain language.
- **No stacking.** Every build starts from the original file,
  never from the previous build.
- **Conflicts are explicit.** Two mods changing the same resource:
  the later one in load order wins, and the conflict is logged
  with both mods named.
- **Single player only.** No DRM, anti-cheat, or multiplayer
  surface is touched. This is archive tooling for a single-player
  game.

## Layout

- `src/forgeprobe/` - the `.forge` container reader and writer,
  and the `.data` resource layer.
- `src/forgehand/` - the handler: apply, restore, status,
  launch, the first launch bootstrap, the journal, and the
  mods-folder watcher.
- `tools/` - the LZO1X-999 compressor helper source and its
  Windows build script.
- `research/` - the Syndicate format notes and the provenance log
  for every format fact taken from a public source.
- `tests/` - the test suite (stdlib unittest).

## Roadmap

1. Whole-entry (non-container) mod payloads.
2. Nexus release for Syndicate. Unity and Odyssey releases
   after, each on the one-game rule.
