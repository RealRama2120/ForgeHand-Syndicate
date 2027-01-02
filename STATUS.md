# Status

ForgeHand: Syndicate is released, and development continues.
One caution about versions: the published 1.1.0 release has a
fault in its launcher file, so its shortcut launches do not
work. The fault is fixed in the upcoming 1.1.1 release, and
until 1.1.1 is out, 1.0.0 is the last fully working release.

The current release runs at game launch: setup points the
game's own desktop shortcut at ForgeHand, and launching the
game the usual way syncs first. It syncs `.data` payload mods into every forge
in the game folder, merging mods at the resource level with
conflicts settled by load order. Each original forge is backed up
first and checked against a recorded hash, every build starts from
that original, and removing all the mods puts the original files
back byte for byte. Nothing runs in the background between
launches.

Known limits:

- Only resource payloads are merged. A payload that replaces a
  whole entry, which is how some texture mods ship, is not merged:
  the sync for its forge fails, the game does not start, and the
  reason is logged.
- A payload whose entry lives in more than one forge, or in no
  forge at all, is refused and skipped, with the reason logged.
  The other payloads still apply and the game still launches.
  ForgeHand never guesses which forge a payload belongs to.
- Mods that ship a whole replacement `.forge` file are not
  handled. Install those the way their authors describe.
- If a game file matches neither the recorded original nor the
  build ForgeHand put in place (a game update or repair, for
  example), ForgeHand refuses to touch it and the launch
  through the shortcut stops, with the reason logged. Running
  the restore command puts the recorded original back.
- A damaged journal file in the data folder makes sync and
  restore fail visibly, with the reason logged, and nothing is
  changed.
- A launch while another ForgeHand run is in progress stops
  with a message saying so. After a crash, a leftover block
  clears on its own within two hours.
- Launching the game from inside Ubisoft Connect or the Epic
  launcher never syncs mods; only launching through the
  game's desktop shortcut does.
- This release covers Assassin's Creed Syndicate only. Unity and
  Odyssey get their own separate releases.
