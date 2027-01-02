# Status

ForgeHand: Syndicate is released, and development continues.
The current release is 1.3.0. Version 2.0.0 is in development
and changes how ForgeHand starts. Note (Jan 2, 2027): the
setup step is removed in 2.0.0. Install is putting dxgi.dll
and the forgehand folder into the game folder and launching
the game. The handler readies itself on the first launch.

In 2.0.0, ForgeHand runs first at every launch, however the
game is launched: the desktop shortcut, Ubisoft Connect, and
Epic all sync. It syncs `.data` payload mods into every forge
in the game folder, merging mods at the resource level with
conflicts settled by load order. Each original forge is backed up
first and checked against a recorded hash, every build starts from
that original, and removing all the mods puts the original files
back byte for byte. Nothing runs in the background between
launches. The first launch after installing takes a few minutes
while ForgeHand makes its backup of the original game files.
Later launches are quick.

Known limits:

- Only resource payloads are merged. A payload that replaces a
  whole entry, which is how some texture mods ship, is not merged:
  the sync for its forge fails, the game does not start, and the
  reason is logged.
- A payload whose entry lives in more than one forge is routed
  by content where the contents settle it, and refused and
  skipped where they do not, with the reason logged. A payload
  whose entry lives in no forge at all is refused and skipped
  the same way. The other payloads still apply and the game
  still launches. ForgeHand never guesses which forge a payload
  belongs to.
- Mods that ship a whole replacement `.forge` file are not
  handled. Install those the way their authors describe.
- If a game file matches neither the recorded original nor the
  build ForgeHand put in place (a game update or repair, for
  example), ForgeHand refuses to touch it and the launch
  stops, with the reason logged.
- A damaged journal file in the data folder makes sync and
  restore fail visibly, with the reason logged, and nothing is
  changed.
- A launch while another ForgeHand run is in progress stops
  with a message saying so. After a crash, a leftover block
  clears on its own within two hours.
- A dxgi.dll in the game folder that is not ForgeHand's is
  never replaced.
- This release covers Assassin's Creed Syndicate only. Unity and
  Odyssey get their own separate releases.
