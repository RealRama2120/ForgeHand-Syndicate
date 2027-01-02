![ForgeHand: Syndicate](assets/banner.png)

# ForgeHand: Syndicate

An automatic mod handler for *Assassin's Creed Syndicate* on PC. It
does the `.forge` archive work that Syndicate mods have always needed
by hand. No window to operate. Nothing runs in the background.

Syndicate mods ship in two shapes. Some are a whole replacement
`.forge` file: one mod wins, the rest are overwritten. Others are
loose `.data` payload files that you are expected to unpack and
repack yourself with a manual tool. ForgeHand takes the loose files.

Using it is four steps. Put ForgeHand's files in the game folder.
Play once. Drop your mods' `.data` files into
`ForgeHandData\Mods`. Play again. At
each launch ForgeHand runs first, syncs the game's forges with the
mods it finds, and then the game starts. Take a mod's file out and
the next launch puts the original files back for it.

**This project contains no game files, and neither will any
release.** You need your own copy of the game.

## Download

Get `forgehand-windows.zip` from the latest release on the
[releases page](https://github.com/RealRama2120/ForgeHand-Syndicate/releases).
Unzip it. You get a `forgehand` folder and a `dxgi.dll` file next to
it. Keep them together. No Python needed.

## How it works

- ForgeHand runs only at launch, in the moment the game starts.
  Then it gets out of the way.
- Launch the game any way you like: the desktop shortcut, Ubisoft
  Connect, or Epic. ForgeHand runs first each time.
- Before it changes anything, it keeps a backup of each original
  forge, checked against a recorded hash.
- Every build starts from that original, never from the last build,
  so changes cannot stack up or drift.
- Mods are merged at the level of individual resources inside each
  `.data` entry, across every forge in the game folder. Two mods
  that touch the same entry usually combine. When they change the
  same resource, the later mod in load order wins. Load order
  inside the Mods folder is file name order, and every conflict is
  written to the log.
- If nothing changed since the last launch, it does nothing and
  the game starts at once.
- If a sync fails partway, the forges it already rebuilt stay
  rebuilt, forges after the failing one are still processed,
  only the failing forge is unchanged, the game does not start,
  and the reason is written to a plain language log
  (`forgehand.log`, in the ForgeHandData folder inside your game
  folder).

## Requirements

- Windows PC.
- Your own copy of *Assassin's Creed Syndicate* (PC).
- Mods that ship `.data` payload files (the numbered kind, for
  example `2185_-_ACVI_CHR_P_JacobFrye.data`).
- The dlc_14 forge must be in your install
  (`dlc_14\DataPC_14_dlc.forge` inside the game folder). It is
  part of a normal install. ForgeHand checks the game folder on
  the first launch and stops if the game is not there.
- Free space on the drive the game is installed on for the
  backups and builds: at the moment a forge is swapped, it
  briefly needs about three copies of itself on disk beyond
  the game file (the backup, the new build, and the install
  copy), settling back to one extra copy (the backup) once the
  swap is done. The dlc_14 forge is about 1.5 GB, so that is
  about 4.5 GB at the busiest moment for that forge.

## Install

One step. Put `dxgi.dll` and the `forgehand` folder from the
unzipped download into your game folder, next to the game program.
That is the whole install. There is no setup to run.

The first launch after that takes a few minutes. ForgeHand makes
its backup of the original game files and readies itself. Later
launches are quick.

ForgeHand never replaces a `dxgi.dll` that is not its own. If
another tool's `dxgi.dll` is already in the game folder, ForgeHand
leaves it alone.

If mods never apply, check that `dxgi.dll` is in the game folder
next to `ACS.exe`.

Through Vortex: install ForgeHand in Vortex as a normal mod for
Syndicate and deploy. The files land in the game folder. That is
the whole install on this route too.

## Add mods

Drop your mods' `.data` files into
`<game folder>\ForgeHandData\Mods`. The folders appear on the first
launch. Files in subfolders are ignored.

Then play. Removing a mod is taking its file out of the Mods
folder. The next launch puts the original files back for it.

Mods deployed by Vortex put their `.data` files in the game
folder. Copy them into the Mods folder.

## Uninstall

Two ways. Pick one.

Way one: open a command prompt in the `forgehand` folder inside
your game folder and run

```
forgehand.exe uninstall
```

Your original forges go back, each checked against its recorded
hash. ForgeHand's own files and its `dxgi.dll` are removed. The
`forgehand` folder itself stays, because the running program
cannot delete its own folder. You can delete it by hand
afterwards. Your mod files stay in `ForgeHandData\Mods`.
Deleting that folder by hand is optional, and it removes the
mod files too.

Way two: delete the `forgehand` folder from your game folder,
then launch the game twice. Launch once, wait a minute, then
launch again.

- First launch: your original forges go back. Nothing is
  removed on that launch, so if the program comes back (a
  Vortex redeploy, an antivirus restore), nothing was lost.
- Second launch: ForgeHand's own files are deleted, and its
  `dxgi.dll` is renamed to `dxgi.dll.forgehand-disabled`, which
  nothing loads. You can delete that file. A note,
  `ForgeHand-removal.txt`, appears in the game folder saying
  what happened.

Your mod files are never deleted. They stay in
`ForgeHandData\Mods`.

If a forge cannot be put back, because it matches neither the
recorded original nor the build ForgeHand put in place (the game
update case), the uninstall stops and says why. Nothing is left
half removed. On the second way, a forge changed by a game update
is skipped, not overwritten, and its backup is kept.

Do not delete `ForgeHandData` while you still use ForgeHand: it
holds the backups, and a build in place cannot be put back
without its backup.

If Vortex purges ForgeHand's files, or `dxgi.dll` goes missing
while mods are applied, the modded forges stay in place with
nothing running. Put `dxgi.dll` and the `forgehand` folder back
and launch the game once, or verify the game files in the store
app. Do not delete `ForgeHandData` first: it holds the backups
that make recovery work.

## Scope

ForgeHand merges resource payloads. These are `.data` files
that hold collections of resources. Most Syndicate mods ship
this way.

A payload that replaces a whole entry outright cannot be
merged. Some texture mods ship this way. For that payload, the
sync for its forge fails. The game does not start. The reason
is written to the log.

A payload whose entry lives in no forge at all is refused and
skipped. The reason is logged. The other payloads still apply.
The game still launches.

A payload whose entry lives in more than one forge is compared
with each forge's own stock copy of the entry. The comparison
is resource by resource. If its contents match one forge's
copy where the other copies differ, it goes to that forge. If
the contents settle nothing, it is refused the same way. It is
also refused if the contents point at more than one forge.
ForgeHand never guesses which forge a payload belongs to.

Mods that ship a whole replacement `.forge` file are not
handled either. Install those the way their authors describe.
Do not mix them with ForgeHand on the same forge.

Three more stops to know about:

- If a game file matches neither the recorded original nor the
  build ForgeHand put in place, ForgeHand refuses to touch it.
  A game update or repair through Ubisoft Connect or Epic can
  leave a file like this. Sync, restore and uninstall all stop.
  The reason is in the log. The file is left exactly as it is.
  ForgeHand cannot tell an updated game file from a damaged
  one. It never overwrites a file it cannot account for. No
  setting adopts the file now in place as the original.
- If a journal file in `ForgeHandData` is damaged, sync and
  restore fail with the reason in the log, and nothing is
  changed, until the damaged file is dealt with.
- If a launch happens while another ForgeHand run is still in
  progress, it stops with a message saying so. After a crash,
  a leftover block from the dead run clears on its own within
  two hours.

## Credits

ForgeHand is by Rama2120. An unofficial fan project, not affiliated
with or endorsed by Ubisoft. *Assassin's Creed* is a trademark of
Ubisoft Entertainment. No game assets are included in or
distributed with this project.
