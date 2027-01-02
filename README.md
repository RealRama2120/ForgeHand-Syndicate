![ForgeHand: Syndicate](assets/banner.png)

# ForgeHand: Syndicate

An automatic mod handler for *Assassin's Creed Syndicate* on PC. It
does the `.forge` archive work that Syndicate mods have always needed
by hand, with no window to operate and nothing running in the
background.

Syndicate mods ship either as a whole replacement `.forge` file (one
mod wins, the rest are overwritten) or as loose `.data` payload files
you are expected to unpack and repack yourself with a manual tool.
ForgeHand takes the loose files. Run setup once, drop your mod
payloads into its Mods folder, and launch the game the way you
always do. Setup points the game's own desktop shortcut at
ForgeHand (same shortcut, same icon; nothing new appears on
your desktop), and at each launch it syncs the game's forges
with the payloads it finds: added or changed mods are merged
in, and if the Mods folder is empty your original files go
back, byte for byte.

**This project contains no game files, and neither will any
release.** You need your own copy of the game.

## Download

Get `forgehand-windows.zip` from the latest release, 1.2.0,
on the [releases page](https://github.com/RealRama2120/ForgeHand-Syndicate/releases).
Unzip it anywhere and keep the folder together: the program needs
the files that sit next to it. No Python needed.

Check your download before running anything. The release page
shows the zip's SHA-256 digest next to the file. Compare it with
your copy: open a command prompt in the folder you unzipped to
and run

```
certutil -hashfile forgehand-windows.zip SHA256
```

If the two do not match, stop: do not run the program. Delete
the download and get it again from the releases page, and if it
still does not match, leave it alone and report the mismatch.

## How it works

- Nothing runs between launches. ForgeHand only works in the
  moment you start the game, then it gets out of the way.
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
- Your own copy of *Assassin's Creed Syndicate* (PC). The game is
  launched through Ubisoft Connect, which is also how the Epic
  Games Store copy starts.
- Mods that ship `.data` payload files (the numbered kind, for
  example `2185_-_ACVI_CHR_P_JacobFrye.data`).
- The dlc_14 forge must be in your install
  (`dlc_14\DataPC_14_dlc.forge` inside the game folder). It is
  part of a normal install; setup checks for it and stops if it
  is not there.
- Free space on the drive the game is installed on for the
  backups and builds: at the moment a forge is swapped, it
  briefly needs about three copies of itself on disk beyond
  the game file (the backup, the new build, and the install
  copy), settling back to one extra copy (the backup) once the
  swap is done. The dlc_14 forge is about 1.5 GB, so that is
  about 4.5 GB at the busiest moment for that forge.

## Install

1. Unzip `forgehand-windows.zip`. Run the program from the
   unzipped folder, not from inside the zip window.
   First run only: Windows may show a SmartScreen prompt
   ("Windows protected your PC") because the program is
   unsigned. Choose "More info", then "Run anyway".
2. Double-click `forgehand.exe`. It looks for the game (the
   Epic launcher's install records, then Ubisoft Connect's
   registry entry), shows the one folder it finds, and asks
   before using it. Setup points the game's desktop shortcut
   at a small launcher file in the game folder. The shortcut
   keeps its name and icon, and nothing new appears on your
   desktop.
   - Nothing found, or the wrong folder? Open a command
     prompt in the unzipped folder and name the folder
     yourself:

     ```
     forgehand.exe --game "C:\Path\To\Assassin's Creed Syndicate" setup
     ```

     Use your own game folder path. Your launcher lists it
     on the game's properties or manage page.
   - No desktop shortcut? Setup says so and wires nothing.
     Make a shortcut to `ForgeHandLaunch.vbs` in the game
     folder and launch through that instead.
3. Copy your mods' `.data` payloads into
   `<game folder>\ForgeHandData\Mods`. Create the folder if
   it is not there yet. Payloads in subfolders are ignored.
4. Launch the game through its shortcut. The first launch
   takes a few minutes: backup first, then the first build.
   Later launches are fast unless your mods change.

Notes:

- Launching from inside Ubisoft Connect or Epic never syncs
  mods. Only the shortcut does.
- Moved the game to another folder? Run
  `forgehand.exe uninstall`, then run setup again with the
  new folder.

Through Vortex: install and deploy ForgeHand as a normal
mod, then do step 2 once from the `forgehand` folder inside
the game folder. Vortex does not run programs, so that one
step is yours. Mods deployed by Vortex put their payloads in
the game folder; copy them into the Mods folder (step 3).

## Uninstall

One command, from a command prompt in the program folder:

```
forgehand.exe uninstall
```

1. Your original forges go back, each checked against its
   recorded hash.
2. The shortcut goes back the way it was; the launcher
   file and the recorded setup are removed.
3. Delete the `forgehand` folder and the `ForgeHandData`
   folder in your game folder. Take any payloads you want
   to keep out of its Mods folder first.

If a forge cannot be put back (it matches neither the
recorded original nor the build ForgeHand put in place, the
game update case), the uninstall stops before step 2 and
says why. Nothing is left half removed.

The short way: delete the `forgehand` folder (or remove
ForgeHand in Vortex), then launch the game through its
shortcut twice.

- First launch: your original forges go back. Nothing else
  changes, so if the program comes back (a Vortex redeploy,
  an antivirus restore), nothing was lost.
- Second launch: the original shortcut goes back,
  ForgeHand's own files are deleted, and the launcher
  deletes itself. A note, `ForgeHand-removal.txt`, appears
  in the game folder saying what happened.
- Your payloads are never deleted. They stay in
  `ForgeHandData\Mods`.
- A forge changed by a game update is skipped, not
  overwritten. Its backup is kept, and the note says so.
- If a check fails, the removal stops, the game still
  starts, and the removal tries again at the next launch.

Deleted the `ForgeHandData` folder by hand as well? The
launcher keeps its own copy of the removal record, so the
two launches still finish the removal: the shortcut goes
back and the launcher deletes itself. Forges whose backups
went with the folder stay as they are, and the note says
so. Do not delete `ForgeHandData` while you still use
ForgeHand: it holds the backups, and a build in place
cannot be put back without its backup.

## Scope

ForgeHand merges resource payloads: `.data` files that hold
collections of resources, which is what most Syndicate mods ship. A
payload that replaces a whole entry outright, which is how some
texture mods ship, cannot be merged: the sync for its forge
fails, the game does not start, and the reason is written to
the log. A payload whose entry lives in no forge at all is
refused and skipped, with the reason logged; the other payloads
still apply and the game still launches. A payload whose entry
lives in more than one forge is first compared, resource by
resource, with each forge's own stock copy of the entry: if
its contents match one forge's copy where the other copies
differ, it goes to that forge. If the contents settle nothing,
or point at more than one forge, it is refused the same way.
ForgeHand never guesses which forge a payload belongs to.
Mods that ship a whole replacement `.forge` file are
not handled either. Install those the way their authors describe,
and do not mix them with ForgeHand on the same forge.

Three more stops to know about:

- If a game file matches neither the recorded original nor the
  build ForgeHand put in place, which is what a game update or
  repair through Ubisoft Connect or Epic leaves behind,
  ForgeHand refuses to touch it: sync, restore and uninstall
  all stop, with the reason in the log, and the file is left
  exactly as it is. ForgeHand cannot tell an updated game file
  from a damaged one, so it never overwrites a file it cannot
  account for, and there is no setting that adopts the file
  now in place as the original.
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
