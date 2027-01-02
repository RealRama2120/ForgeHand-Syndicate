"""Sync for a whole game folder: every forge in it at once.

The Handler covers one forge. This is the layer above it, used by
the launch trigger when no single forge was named:

- Every .forge file under the game folder is found, in sorted
  order so runs are deterministic. Directory links are followed,
  with a guard against link cycles, so a library moved with
  junctions does not hide its forges. The handler data folder is
  skipped: its scratch files are not game forges.
- Each payload in the mods folder is routed to exactly one forge:
  the forge whose entry table holds the entry the payload is for,
  matched by entry name, or by entry number with a matching name
  when the payload file name carries both. Entry tables are read
  through forgeprobe, which reads headers, the index and the name
  table only; payload bytes are never loaded for routing.
- A payload no forge holds is refused, with the reason written to
  the log, and the rest still sync. A payload whose entry lives
  in more than one forge gets one more check before it is
  refused: its resources are compared with each forge's own
  stock copy of the entry (the vanilla backup when ForgeHand
  holds one, the forge in the game folder otherwise). A
  resource the payload carries unchanged from one forge's
  copy, where another forge's copy of the same resource
  differs, proves the payload was made from the first forge,
  and it is routed there. Contents that settle nothing, or
  that point at more than one forge, are refused like before.
  ForgeHand never guesses which forge a payload belongs to:
  only an outright content proof routes a shared entry.
- Each forge is then brought in line by its own Handler, with its
  own backup and journal, exactly as a single-forge sync does.
  A forge that has a build in place but no payloads routed to it
  any more is restored to vanilla, so emptying the mods folder
  restores every forge ForgeHand has touched.
- Two discovered files that are byte for byte the same forge
  (a backup copy of a forge kept inside the game folder, say)
  count as one forge for routing, under the canonical location:
  the copy in a dlc folder over a stray copy at the root or in
  a backup looking subfolder. Without that, keeping a copy of
  a forge in the game folder would make every payload for it
  ambiguous and stop all modding.
- One run lock covers a whole sync or restore, not one forge
  at a time, so two runs can never interleave forge by forge.
"""
from __future__ import annotations

import fnmatch
import json
from pathlib import Path

from forgeprobe.container import ContainerError, DataContainer
from forgeprobe.forge import Forge, ForgeError

from .handler import (CLEANUP_NAME, DEFAULT_FORGE, Handler,
                      HandlerError, Refusal,
                      RestoreResult, RunLock, RunLockHeldError,
                      SyncResult,
                      backup_path_for, clear_cleanup_absence,
                      cleanup_record_damage,
                      default_data_dir, expand_sources, forge_key,
                      parse_payload_name, sha256_file)

_LIVE_STATES = ("applied", "applying", "restoring")


def _describe(number, name) -> str:
    if number is not None and name is not None:
        return f"entry {number} ({name})"
    if name is not None:
        return f"an entry named {name}"
    return f"entry {number}"


def _read_journal_file(path):
    """Read one journal file: (journal, damage).

    Exactly one of the two is None. A journal is damaged when
    it cannot be read at all, and just as much when it parses
    but is not a record (a list, a string, a number), names no
    forge, or records no state: in every one of those shapes
    the forge it belongs to cannot be accounted for, and
    treating the file as merely absent, or letting a raw
    AttributeError escape from a field lookup on the wrong
    shape, would either strand that forge in silence or block
    every other forge behind a cryptic crash.
    """
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, ValueError) as e:
        return None, str(e)
    if not isinstance(data, dict):
        return None, "the file does not hold a journal record"
    if not data.get("forge"):
        return None, "the journal does not name a forge"
    if "state" not in data:
        return None, "the journal does not record a state"
    return data, None


def _canonical_rank(rel: str):
    """How canonical a forge location is, lowest first.

    A forge inside a dlc folder is the game's own layout; a
    copy at the game folder root, or under a folder whose name
    says backup, copy or old, is a stray. When two discovered
    files are the same forge byte for byte, routing uses the
    most canonical one and ignores the rest.
    """
    parts = rel.split("/")
    folders = [part.casefold() for part in parts[:-1]]
    name = parts[-1].casefold()
    backup_like = ("copy" in name or "backup" in name
                   or any(word in folder for folder in folders
                          for word in ("backup", "copy", "old")))
    dlc_like = any(folder.startswith("dlc") for folder in folders)
    return (1 if backup_like else 0,
            0 if dlc_like else 1,
            0 if folders else 1,
            rel)


class MultiForgeSync:
    def __init__(self, game_dir, data_dir=None):
        self.game_dir = Path(game_dir)
        self.data_dir = (Path(data_dir) if data_dir
                         else default_data_dir(self.game_dir))
        # The whole-run lock, while a sync or restore holds
        # it; see _acquire_run_lock.
        self._run_lock = None

    def _handler(self, forge_relpath: str) -> Handler:
        handler = Handler(self.game_dir, forge_relpath,
                          self.data_dir)
        if self._run_lock is not None:
            # This run already holds the data folder's lock
            # for the whole operation. A Handler that finds a
            # lock already recorded on it treats taking the
            # lock as done (its own re-entrancy rule), so the
            # per-forge calls respect the whole-run lock
            # instead of failing against it or taking the lock
            # one forge at a time.
            handler._lock = self._run_lock
        return handler

    def _acquire_run_lock(self):
        """Take the data folder's run lock for a whole sync
        or restore; return a release callable.

        The per-forge Handler calls take the same lock one
        forge at a time when they run on their own. Left at
        that, a multi-forge run would hold no lock between
        forges, and a second run could interleave with it
        forge by forge. Holding one lock across the whole
        operation closes that gap; a second run starting
        meanwhile fails plainly, the same as a second
        single-forge run does.
        """
        lock = RunLock(self.data_dir)
        lock.acquire()
        self._run_lock = lock

        def release():
            self._run_lock = None
            lock.release()

        return release

    def _log(self, message: str) -> None:
        # One shared log for the whole game folder. Any handler
        # writes to it; the default forge's handler is as good as
        # any for that.
        self._handler(DEFAULT_FORGE).log(message)

    # ---------- discovery and routing ----------

    def discover_forges(self) -> list:
        """Relative paths of every .forge file in the game folder.

        Sorted, with forward slashes. The data folder is skipped:
        it holds backups and scratch build files, not game forges.

        Directory links are followed on purpose: a game library
        moved with junctions or symlinks can leave whole folders
        behind a link, and the forges there are still game forges.
        The walk is an explicit stack rather than a recursive
        glob, because a glob does not follow directory links.
        Every directory is entered once, keyed by its resolved
        path, so a link pointing back at a folder already seen
        cannot send the walk around in circles, and no forge is
        reported twice.
        """
        found = []
        if not self.game_dir.is_dir():
            return found
        data_dir = self.data_dir.resolve()
        visited = set()
        stack = [self.game_dir]
        while stack:
            folder = stack.pop()
            try:
                resolved = folder.resolve()
            except OSError:
                continue
            if resolved in visited:
                continue
            visited.add(resolved)
            if resolved == data_dir or data_dir in resolved.parents:
                continue
            try:
                children = sorted(folder.iterdir(),
                                  key=lambda p: p.name)
            except OSError:
                continue
            for child in children:
                if child.is_dir():
                    stack.append(child)
                elif child.is_file() and \
                        fnmatch.fnmatch(child.name, "*.forge"):
                    found.append(
                        child.relative_to(self.game_dir).as_posix())
        return sorted(found)

    def _dedupe_discovered(self, forge_relpaths) -> list:
        """Collapse byte-identical discovered forges to one.

        Two files with the same size and the same hash are
        the same forge twice: a backup copy of a forge kept
        inside the game folder is the usual case. Routing
        treats them as the one forge at the canonical
        location (see _canonical_rank) and logs each ignored
        copy, so keeping such a copy costs the user a log
        line, not every payload for that forge being refused
        as ambiguous. Files are hashed only when another
        discovered file shares their size, so a normal
        install pays nothing for this.
        """
        by_size = {}
        for rel in forge_relpaths:
            try:
                size = (self.game_dir / rel).stat().st_size
            except OSError:
                continue
            by_size.setdefault(size, []).append(rel)
        ignored = set()
        for rels in by_size.values():
            if len(rels) < 2:
                continue
            by_hash = {}
            for rel in rels:
                try:
                    digest = sha256_file(self.game_dir / rel)
                except OSError:
                    continue
                by_hash.setdefault(digest, []).append(rel)
            for group in by_hash.values():
                if len(group) < 2:
                    continue
                group.sort(key=_canonical_rank)
                kept = group[0]
                for rel in group[1:]:
                    ignored.add(rel)
                    self._log(
                        f"the forge {rel} is a byte for byte "
                        f"copy of {kept}, so the copy is "
                        "ignored and payloads route to "
                        f"{kept}")
        return [rel for rel in forge_relpaths
                if rel not in ignored]

    def _build_index(self, forge_relpaths) -> dict:
        """Entry tables for routing: relpath -> list of entries.

        Forge.open reads the header, index and name table only.
        A forge that cannot be read is left out of the sync, with
        the reason logged; payloads meant for it are then refused
        as unplaced rather than sent somewhere wrong.
        """
        index = {}
        for rel in forge_relpaths:
            try:
                forge = Forge.open(self.game_dir / rel)
            except (ForgeError, OSError) as e:
                self._log(f"the forge {rel} could not be read, so "
                          f"it is left out of this sync ({e})")
                continue
            index[rel] = forge.entries
        return index

    def _route(self, sources, index):
        """Split payloads into per-forge lists plus refusals.

        A payload routes when exactly one entry in exactly one
        forge matches it, or when its entry lives in more than
        one forge and the content check in _route_by_content
        proves which forge it was made from. Zero matches means
        no forge holds the entry. Anything else is refused,
        never guessed.
        """
        routed = {}
        refused = []
        for src in sources:
            number, name = parse_payload_name(src.name)
            matches = []
            for rel in sorted(index):
                for entry in index[rel]:
                    if name is not None:
                        if entry.name == name and \
                                (number is None
                                 or entry.number == number):
                            matches.append((rel, entry))
                    elif number is not None and \
                            entry.number == number:
                        matches.append((rel, entry))
            wanted = _describe(number, name)
            if len(matches) == 1:
                routed.setdefault(matches[0][0], []).append(src)
            elif not matches:
                reason = (f"no forge in the game folder holds "
                          f"{wanted}")
                refused.append(Refusal(src.name, reason))
                self._log(f"skipped {src.name}: {reason}; the "
                          "payload was not applied")
            else:
                places = ", ".join(
                    f"{rel} entry {entry.number}"
                    for rel, entry in matches)
                status, win_rel, win_count = \
                    self._route_by_content(src, matches)
                if status == "matched":
                    win_entry = next(
                        entry for rel, entry in matches
                        if rel == win_rel)
                    routed.setdefault(win_rel, []).append(src)
                    self._log(
                        f"matched {src.name} to {win_rel} by "
                        f"content: {win_count} resource(s) in "
                        f"the payload match that forge's copy "
                        f"of entry {win_entry.number}, where "
                        "another forge's copy of the entry "
                        "differs; the payload is routed there")
                    continue
                if status == "mixed":
                    reason = (
                        f"{wanted} matches more than one place "
                        f"({places}), and its contents match "
                        "more than one of those forges, so there "
                        "is no safe way to tell which forge it "
                        "belongs to")
                elif status == "unsettled":
                    reason = (
                        f"{wanted} matches more than one place "
                        f"({places}), and comparing its contents "
                        "with each forge's copy of the entry did "
                        "not settle which forge it belongs to")
                else:
                    reason = (
                        f"{wanted} matches more than one place "
                        f"({places}), so there is no safe way to "
                        "tell which forge it belongs to")
                refused.append(Refusal(src.name, reason))
                self._log(f"skipped {src.name}: {reason}; the "
                          "payload was not applied")
        return routed, refused

    def _route_by_content(self, src, matches):
        """Settle a payload whose entry lives in more than one
        forge from the payload's own contents.

        Returns (status, relpath, count). Status "matched"
        means exactly one forge was proven, and relpath and
        count (the number of its proving resources) are set.
        "mixed" means the contents point at more than one
        forge, "unsettled" means they settle nothing, and
        "skipped" means the check does not apply (the matches
        are not one entry each in at least two forges), so the
        plain refusal stands.

        A resource proves a forge when the payload carries it
        with exactly that forge's stock bytes while another
        candidate forge's stock holds different bytes for it:
        the mod did not change that resource, so its bytes
        could only have come from the forge whose copy they
        match. A resource the stocks agree on, a resource the
        mod changed, and a resource only one stock holds prove
        nothing either way.
        """
        by_forge = {}
        for rel, entry in matches:
            by_forge.setdefault(rel, []).append(entry)
        candidates = {}
        for rel, entries in by_forge.items():
            if len(entries) == 1:
                candidates[rel] = entries[0]
        if len(candidates) < 2:
            return "skipped", None, 0
        try:
            payload = DataContainer.parse(src.read_bytes())
        except (OSError, ContainerError):
            return "unsettled", None, 0
        payload_bodies = {}
        for resource in payload.resources:
            payload_bodies.setdefault(resource.file_id,
                                      resource.body)
        stocks = {}
        for rel, entry in candidates.items():
            stock = self._stock_container(rel, entry)
            if stock is None:
                continue
            bodies = {}
            for resource in stock.resources:
                bodies.setdefault(resource.file_id, resource.body)
            stocks[rel] = bodies
        if len(stocks) < 2:
            return "unsettled", None, 0
        proving = {rel: 0 for rel in stocks}
        for fid, body in payload_bodies.items():
            holders = [rel for rel, bodies in stocks.items()
                       if fid in bodies]
            if len(holders) < 2:
                continue
            for rel in holders:
                if stocks[rel][fid] == body and any(
                        stocks[other][fid] != body
                        for other in holders if other != rel):
                    proving[rel] += 1
        winners = [rel for rel, count in proving.items()
                   if count > 0]
        if len(winners) == 1:
            rel = winners[0]
            return "matched", rel, proving[rel]
        if len(winners) > 1:
            return "mixed", None, 0
        return "unsettled", None, 0

    def _stock_container(self, rel, entry):
        """The stock resource container for one entry of one
        forge, or None when it cannot be read.

        The stock copy is the vanilla backup when ForgeHand
        holds one for the forge. Before the first apply there
        is no backup, and the forge in the game folder is then
        the stock copy, because ForgeHand has never changed
        it. A stock copy that cannot be opened, an entry that
        is not in it under the same number and name, or an
        entry that does not hold a resource container all
        give None: a copy that cannot be read proves nothing.
        """
        backup = backup_path_for(self.data_dir, rel)
        source = backup if backup.is_file() else self.game_dir / rel
        try:
            forge = Forge.open(source)
            if entry.number >= len(forge.entries):
                return None
            stock_entry = forge.entries[entry.number]
            if stock_entry.name != entry.name:
                return None
            return DataContainer.parse(
                forge.extract_entry(stock_entry))
        except (ForgeError, OSError, ContainerError):
            return None

    def _journaled_forges(self) -> dict:
        """Forge identity -> (relpath, journal state), from the
        data folder.

        This is how a forge with a build in place is found even
        when no payload routes to it any more, so it can be
        restored. The dict is keyed by the folded forge
        identity, so two journal files naming the same forge
        in different cases are one forge here, not two; the
        relpath kept with each entry is the one the journal
        recorded, in its own case, for opening and display. A
        damaged journal file cannot be read into this dict;
        _damaged_journals names those, and the sync counts
        each one as a failure rather than quietly leaving its
        forge out.
        """
        found = {}
        if not self.data_dir.is_dir():
            return found
        for path in sorted(self.data_dir.glob("journal*.json")):
            journal, damage = _read_journal_file(path)
            if journal is None:
                continue
            rel = journal["forge"]
            found[forge_key(rel)] = (
                rel.replace("\\", "/"), journal["state"])
        return found

    def _damaged_journals(self) -> list:
        """Journal files in the data folder that cannot be
        read, as (file name, reason) pairs.

        A damaged journal means a forge ForgeHand has worked
        on cannot be accounted for: whether it holds a build,
        and what its vanilla hash is, are both in that file.
        Leaving such a forge out of a sync in silence could
        strand a build in place with no one reporting it, so
        the callers count every damaged journal as a failure.
        """
        damaged = []
        if not self.data_dir.is_dir():
            return damaged
        for path in sorted(self.data_dir.glob("journal*.json")):
            _journal, damage = _read_journal_file(path)
            if damage is not None:
                damaged.append((path.name, damage))
        return damaged

    # ---------- sync ----------

    def sync(self, mods_dir) -> SyncResult:
        """Bring every forge in the game folder in line with the
        mods folder. Same contract as Handler.sync: if anything
        that had to happen failed, the result is not ok and the
        caller should not launch the game."""
        # A sync means the program ran, so any absence the
        # the DLL marked is over.
        clear_cleanup_absence(self.data_dir)
        try:
            release = self._acquire_run_lock()
        except RunLockHeldError as e:
            message = str(e) or e.__class__.__name__
            self._log("another ForgeHand sync is already "
                      "running, so this sync is standing "
                      f"down: {message}")
            return SyncResult(False, "none", message,
                              already_running=True)
        except Exception as e:
            message = str(e) or e.__class__.__name__
            self._log(f"sync failed: {message}")
            return SyncResult(False, "none", message)
        try:
            return self._sync(Path(mods_dir))
        except Exception as e:
            message = str(e) or e.__class__.__name__
            self._log(f"sync failed: {message}")
            return SyncResult(False, "none", message)
        finally:
            release()

    def _sync(self, mods_dir: Path) -> SyncResult:
        # A missing or damaged cleanup record is healed at
        # the start of the sync, rebuilt from the journals,
        # even when no forge ends up in the work list below
        # and no per-forge sync would run to heal it. A
        # healthy record is left untouched.
        if cleanup_record_damage(self.data_dir) is not None \
                or not (self.data_dir / CLEANUP_NAME).exists():
            self._handler(DEFAULT_FORGE)._refresh_cleanup_record()
        # The mods folder is part of the install the docs
        # describe, so a missing one is made rather than
        # treated as an empty one the user has to know to
        # create by hand.
        mods_dir.mkdir(parents=True, exist_ok=True)
        sources = expand_sources([mods_dir])
        damaged = self._damaged_journals()
        for name, why in damaged:
            self._log(f"the journal file {name} is damaged "
                      f"and cannot be read ({why}); the forge "
                      "it belongs to cannot be checked, so "
                      "this sync counts as failed")
        discovered = self._dedupe_discovered(
            self.discover_forges())
        if sources and not discovered:
            raise HandlerError(
                "no forge files were found under the game folder")
        routed = {}
        refused = []
        if sources:
            index = self._build_index(discovered)
            routed, refused = self._route(sources, index)

        # Work list: every forge with payloads routed to it, plus
        # every forge whose journal says a build is in place or a
        # run was interrupted, which gets an empty list so it is
        # settled or restored. The list is keyed by the folded
        # forge identity, so a forge the journals name in a
        # different case than discovery found it in is the same
        # work item, never a second one; the relpath carried
        # with each item keeps its own case for opening and
        # display.
        work = {}
        for rel, sources in routed.items():
            work[forge_key(rel)] = (rel, sources)
        for key, (rel, state) in self._journaled_forges().items():
            if state in _LIVE_STATES and key not in work:
                work[key] = (rel, [])

        ok = not damaged
        actions = []
        conflicts = []
        parts = []
        for key in sorted(work):
            rel, payloads = work[key]
            if not (self.game_dir / rel).exists():
                # A forge a journal says ForgeHand changed is
                # not in the game folder any more. Its state
                # cannot be checked or settled, so the sync
                # counts as failed: reporting success here
                # would let a launch go ahead on a state
                # nobody accounted for.
                ok = False
                self._log(f"the forge {rel} is named in a journal "
                          "but is not in the game folder any "
                          "more; its state cannot be checked, "
                          "so this sync counts as failed")
                parts.append(f"{rel}: the forge is named in a "
                             "journal but is not in the game "
                             "folder any more, so its state "
                             "cannot be checked")
                continue
            result = self._handler(rel).sync_sources(payloads)
            conflicts.extend(result.conflicts)
            if not result.ok:
                ok = False
            elif result.action != "none":
                actions.append(result.action)
            parts.append(f"{rel}: {result.message}")
        for name, _why in damaged:
            parts.append(f"the journal file {name} is damaged "
                         "and cannot be read; its forge was "
                         "not checked")
        if refused:
            parts.append(f"{len(refused)} payload(s) skipped; the "
                         "reasons are in the log")
        if not parts:
            if sources:
                parts.append("nothing needed to change")
            else:
                parts.append("no mods in the mods folder; every "
                             "forge is in its vanilla state")
        if "applied" in actions:
            action = "applied"
        elif "restored" in actions:
            action = "restored"
        else:
            action = "none"
        return SyncResult(ok, action, "; ".join(parts), conflicts,
                          refused)

    # ---------- restore ----------

    def restore(self) -> RestoreResult:
        """Put every forge with a build in place back to
        vanilla.

        This is what the restore command does when no single
        forge was named: the same set of forges an emptied mods
        folder restores during a launch sync, driven directly
        instead. Each forge is restored by its own Handler. A
        damaged journal counts as a failure, as in a sync: the
        forge it belongs to cannot be accounted for, so the
        restore is not called successful while it is
        unreadable.
        """
        # A restore means the program ran, so any absence the
        # the DLL marked is over.
        clear_cleanup_absence(self.data_dir)
        try:
            release = self._acquire_run_lock()
        except Exception as e:
            message = str(e) or e.__class__.__name__
            self._log(f"restore failed: {message}")
            return RestoreResult(False, message)
        try:
            return self._restore_all()
        except Exception as e:
            message = str(e) or e.__class__.__name__
            self._log(f"restore failed: {message}")
            return RestoreResult(False, message)
        finally:
            release()

    def _restore_all(self) -> RestoreResult:
        damaged = self._damaged_journals()
        for name, why in damaged:
            self._log(f"the journal file {name} is damaged "
                      f"and cannot be read ({why}); the forge "
                      "it belongs to cannot be restored, so "
                      "this restore counts as failed")
        ok = not damaged
        parts = []
        journaled = self._journaled_forges()
        for key in sorted(journaled):
            rel, state = journaled[key]
            if state not in _LIVE_STATES:
                continue
            if not (self.game_dir / rel).exists():
                self._log(f"the forge {rel} is named in a "
                          "journal but is not in the game "
                          "folder any more; it was left alone")
                continue
            result = self._handler(rel).restore()
            if not result.ok:
                ok = False
            parts.append(f"{rel}: {result.message}")
        for name, _why in damaged:
            parts.append(f"the journal file {name} is damaged "
                         "and cannot be read; its forge was "
                         "not restored")
        if not parts:
            parts.append("nothing to restore: ForgeHand has "
                         "not changed any forge")
        return RestoreResult(ok, "; ".join(parts))
