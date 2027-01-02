# Changelog

## 2.0.0

The launch trigger changes completely, and setup is gone. ForgeHand now ships a small dxgi.dll. Install is putting that file and the forgehand folder into the game folder, by hand or by a Vortex deploy, and launching the game. The handler readies itself on the first launch. No change to how mods are built or merged.

### The DLL trigger

- The package contains dxgi.dll next to the forgehand folder. Put both in the game folder. Windows loads the DLL when the game starts, however the game is started: the desktop shortcut, Ubisoft Connect, and Epic all sync now. The limit from earlier versions, that launching inside Ubisoft Connect or Epic never synced, is gone.
- On the first launch call, the DLL runs the handler's sync once and waits for it. A sync that fails stops the launch before the game continues, with the reason in the log and a message naming the log file. A sync that finds another sync already running stands down and the game starts.
- There is no setup command and no setup step. On the first launch, the handler finds no setup record and readies itself from its own location in the game folder: it checks the game folder is a Syndicate install, verifies the dxgi.dll in the game folder is ForgeHand's, and writes the same config and cleanup record the old setup wrote. Nothing is copied, nothing is installed, and the user is not asked anything.
- ForgeHand's DLL is identified by a marker in the file and by its recorded hash, never by its presence alone. A dxgi.dll that is not ForgeHand's is never replaced.

### Migration from 1.x

- On the first launch, the handler spots an install from an earlier version and undoes its wiring first: the original desktop shortcut goes back byte for byte from the kept copy, checked by hash, and the launcher script in the game folder is deleted. If the shortcut cannot be put back, the launch stops with the reason and nothing is half-migrated.

### Removal

- Uninstall puts the vanilla forges back first, with the same hash checks as before, then removes the DLL (only when its hash matches the recorded one; a different DLL is left in place and the message says so) and ForgeHand's state. Run it from the forgehand folder in the game folder: forgehand.exe uninstall. The user's payload files in the Mods folder are never deleted.
- The delete-the-program removal still works, now run by the DLL itself: delete the forgehand folder from the game folder and launch the game twice. The first launch puts the forges back and keeps the safety net; the second launch removes ForgeHand's own state and renames the DLL to dxgi.dll.forgehand-disabled, which can be deleted by hand. A forge that matches neither the recorded original nor the recorded build is skipped, its backup is kept, the removal does not complete, and the note in the game folder says why. State the removal cannot account for is never deleted.

## 1.3.0

Payload routing by content. No change to how mods are built or merged, and no change to setup, uninstall, or removal.

### A payload whose entry lives in two forges

- Some entries live in more than one forge under the same number and name. On a full Syndicate install, entries 2234 and 2235 sit in both the dlc_12 and dlc_14 forges. A payload for such an entry used to be refused outright, because its file name does not say which forge it belongs to. ForgeHand now compares the payload's resources with each forge's own stock copy of the entry before refusing. A resource the payload carries unchanged from one forge's copy, where another forge's copy of that resource differs, proves the payload was made from the first forge, and it is routed there. The match and the proving resource count are written to the log.
- The refusal stays as the fallback. Contents that settle nothing (the forges' copies agree everywhere the payload carries, or every resource that differs between the copies was changed by the mod itself) and contents that point at more than one forge are refused and skipped, with the reason logged. ForgeHand still never guesses which forge a payload belongs to.
- Whether a given payload resolves depends on how much the forges' own copies of its entry differ, which only the copies on the install in front of it can say. The check runs on every sync, against that install.

## 1.2.0

Setup, uninstall, and removal changes. No change to how mods are built or merged.

### Setup finds the game

- Running the program with no command, which is what a double click does, now runs setup when nothing is recorded, and says what is set up and how to remove it when something is. In the no command run only, the window waits for Enter at the end so the result can be read.
- Setup with no game folder named looks for the install in the Epic launcher's install records and in Ubisoft Connect's registry entry. A folder only counts when it holds the game program or the dlc_14 forge. One folder found: it is printed and setup asks before using it. None or more than one: setup stops and says to name the folder with --game, which works as before.

### One command uninstall

- New command: `forgehand uninstall`. It puts the vanilla forges back first, with the same hash checks the restore command runs, then undoes the setup: the shortcut goes back the way it was, and the launcher file and the recorded setup are removed. If a forge cannot be put back, because it matches neither the recorded original nor the build ForgeHand put in place, the uninstall stops before undoing anything and says why. The separate restore and unsetup commands still exist.

### Removal works without the data folder

- The launcher file now carries a copy of the removal record, written at setup and refreshed whenever the record changes. The two stage removal uses the record in the ForgeHandData folder when it is there and the copy in the launcher when it is not, so deleting the program folder and the ForgeHandData folder by hand no longer strands the removal: two launches through the shortcut still put the shortcut back byte for byte and the launcher still deletes itself.
- A forge whose backup went with the deleted folder is skipped rather than failed: there is nothing to restore from, the file is left exactly as it is, and the removal note says the backups were in the deleted folder. The absence mark lives in a ForgeHandData folder the launcher brings back holding only its own state.

### Documentation

- The Scope section now matches the code on game updates: sync, restore, and uninstall all refuse a game file that matches neither the recorded original nor the recorded build, and the earlier advice to delete journal files to adopt updated game files as originals is removed. The program never had that behavior.
- The Download section names 1.2.0 and adds a check step: the release page shows the zip's SHA-256, and the section says how to compare a download against it and what to do when they do not match.

## 1.1.2

A bug fix release for a desktop display fault seen with 1.1.1.

- When the game's shortcut is an internet shortcut (.url), setup replaces it with a wired shortcut file of the same name and deletes the original. Windows Explorer was not always told about the swap, so it could keep drawing the removed shortcut's icon next to the new one, and the desktop showed two icons for the game while ForgeHand was installed. Setup, and the restore that puts the original shortcut back, now tell the Windows shell about the swap as it happens, so the desktop shows the one shortcut that is really there. Which file launches the game did not change, and removal still puts the original shortcut back byte for byte.

## 1.1.1

A bug fix release. It supersedes 1.1.0, whose generated launcher script never ran: two script bugs stopped it from running at all. Everyone on 1.1.0 should update.

### The launcher works at all

- The generated launcher script no longer uses a reserved word as a variable name, so Windows Script Host compiles it instead of showing a compilation error.
- The launcher only sets its working folder after it has confirmed the program is present, so launching after the program folder was deleted reaches the cleanup path instead of an error dialog.
- Starting the game can no longer throw an unhandled error when the uplay protocol is not registered; a failed game start is silent, as designed.
- A record field lookup in the cleanup code can no longer loop forever if a field is missing; the cleanup walk always advances.

### Game updates are no longer overwritten

- Apply, restore, and sync now refuse when the current game file matches neither the recorded original nor the recorded ForgeHand build. A game file changed by something else, such as a Ubisoft Connect update or repair, is left alone and the reason is logged in plain language. Before this fix, the next apply or restore rebuilt from the old backup and silently replaced the newer game files. Recovery after an interrupted run honors the same refusal.
- The cleanup record can no longer lose a forge. If a journal cannot be read, that forge keeps its previous cleanup record entry instead of dropping out, so self removal cannot delete a backup for a forge it never restored.
- A damaged journal in multi forge sync is now a visible failure for that forge instead of a silent skip, so the game is not launched on a half checked install. A journal holding valid JSON of the wrong shape counts as damaged too.
- A sync that changes nothing now also checks that the vanilla backup is still present and still matches its recorded hash, and reports it when it does not. For an unchanged forge whose size and timestamp still match the journal, that check no longer needs a full read of the game file.
- Two launches running at the same time are locked out: taking the run lock is an atomic create, a long run refreshes its stamp while it works, and the staleness window is two hours, so a legitimate long apply on a large forge over a slow drive is never taken over mid run.

### Verify checks every block, and the forge layer is stricter

- The payload checksum check now tests every block in a set, not just the first one. An entry with damage in a later block is reported as broken instead of being certified as good.
- Opening a forge validates header offsets, table positions, entry counts, and entry sizes before trusting them, and refuses a forge whose header version is not the Syndicate version this release is built for. Malformed files fail with a clean error instead of a traceback or a huge memory read.
- Decompression uses the LZO library's safe entry point, and extraction refuses a block that claims more than a block can hold. A crafted or damaged forge fails with a clean error instead of crashing the process.
- The compression helper protocol is validated end to end: frame sizes are checked against the remaining output, the returned block count must match the request, truncated output is a clean error, and a missing or non executable helper path is a clean error. The helper bundled with the program is the only one used; a helper placed in the data folder is ignored.
- Rebuilding a forge streams payloads instead of loading the whole file into memory, refuses to write over its own input file, writes atomically through a temporary file, and refuses unknown replacement entry numbers instead of ignoring them.
- The resource container rejects truncated or inflated records at the point of the problem, reports packed field overflows as container errors, and reports duplicate resource ids in a merge instead of silently dropping one.
- The LZO helper C code checks every allocation, caps the input it will allocate for, computes its output capacity in 64 bit arithmetic, and reports I/O errors with a nonzero exit instead of returning success on a truncated stream.
- A payload whose entry number matches but whose name differs only in letter case is matched instead of refused. A bare number payload whose contents share nothing with the entry it targets is refused instead of applied.
- A forge reached through a symbolic link or a hard link is refused, because applying would replace the link with a plain file. Byte identical copies of a forge inside the game folder no longer make its payloads ambiguous: the copy in the canonical place is used and the others are ignored, with a note in the log.

### The Mods folder is created, and restores cover everything

- Sync creates the Mods folder inside the data folder when it does not exist, which is what the install instructions have always said happens. A new user no longer has to create it by hand.
- The restore command now restores every forge the journals know about, the same as an empty Mods folder launch. Before this fix it restored only the default forge, while the uninstall instructions described the full restore.
- Before a rebuild, the drive is checked for the space the swap needs, about three copies of the forge beyond the game file at the busiest moment, and the run stops with a plain message naming the space needed instead of failing mid copy.
- Installing a rebuilt forge retries briefly when another program, such as an antivirus scan, is holding the file, instead of failing the launch on the spot.

### The launcher cleanup finishes what it starts

- When the game file itself is missing, the cleanup copies the verified backup back in, matching the program side, instead of reporting the forge restored and letting the final stage delete the backup it never used.
- A forge the removal skips, for example because the game had been updated, keeps its vanilla backup. The removal no longer destroys the only original copy of a forge it did not restore, and the removal note says the backup was kept and why.
- The removal resolves the desktop folder as it is at removal time, not as it was at setup time, so a desktop that moved in between (a OneDrive backup toggle does this) still gets its original shortcut back.
- The removal restore checks whether the game file is already the recorded original before it insists on a valid backup, so an interrupted stage two removal can finish on the next launch instead of being stuck forever.
- The removal no longer overwrites whatever file happens to sit at the recorded shortcut path. It checks that the file there is the ForgeHand wired shortcut before replacing it, and if the wired shortcut was renamed it finds that one and removes it instead of leaving a dead shortcut behind.
- The removal note now names the check that failed when a removal stops, and only claims the shortcut was put back when it actually was.

### Setup covers more real machines

- Setup also looks on the Public desktop for the game's shortcut, not only the user's own desktop, and wires it where it sits.
- Setup refuses, in plain words, when the program is being run from inside the downloaded zip without being extracted first, instead of recording an install that points into a temp folder.
- Reinstalling after a completed removal re-wires the shortcut instead of reporting that setup is already done.
- A write Windows refuses during setup is explained in plain words, naming the likely protected folder, instead of showing the raw system error.
- Setup writes the launcher file atomically, so an interrupted setup cannot leave a half written launcher behind.

### Build and documentation

- The build workflow pins every action and the PyInstaller install to exact versions, and the token that can write is confined to the publish job instead of covering the whole build.
- The release text now gives the real setup command instead of telling users to run the program with no command.
- The readme and the status note no longer call 1.1.0 stable, the partway failure wording matches how multi forge sync behaves, the free space wording reflects the real cost, and the known limits name the three refusal behaviors: a game file changed by something else, a damaged journal, and a run already in progress.

## 1.1.0

- Setup was redesigned: one command wires the game's existing desktop shortcut, and the program removes itself in two stages if its folder is deleted, restoring the original forges and the original shortcut.
- Sync covers every forge in the game folder, not only the default one, so mods for the London forge and the DLC forges apply together.
- Known fault, fixed in 1.1.1: the generated launcher script never ran, so a 1.1.0 install never synced and never cleaned up. Update to 1.1.1.

## 1.0.0

- First release. Automatic forge sync for Assassin's Creed Syndicate through the game's desktop shortcut: put payload files in the Mods folder, launch the game, and the forges are rebuilt from the recorded originals each time. Empty the Mods folder and the next launch restores the originals.
