"""Polling watcher for a mods folder. Not used by the
shipped program.

ForgeHand does not run an always-on watcher. The shipped
program syncs the mods folder at launch time: the dxgi.dll
in the game folder runs the sync however the game is
launched, and ForgeHand does nothing in
between; nothing in the command line imports this module.
It is kept in the tree only as
a small self contained building block, and its tests pin the
handler calls it would make if something drove it.

What it would do if it were driven: watch one folder of
.data payloads, and when the folder contents change, bring
the handler back in line with the folder:

- payloads present: apply them, in name order (the load order)
- folder empty or gone: restore the vanilla forge

The loop is a plain polling loop, not a service. Stop
conditions: a threading.Event (or anything with is_set), a
maximum poll count, or KeyboardInterrupt.
"""
from __future__ import annotations

import time
from pathlib import Path


class ModsWatcher:
    def __init__(self, handler, mods_dir, interval=2.0):
        self.handler = handler
        self.mods_dir = Path(mods_dir)
        self.interval = interval
        self._snapshot = None

    def _take_snapshot(self) -> dict:
        snap = {}
        if self.mods_dir.is_dir():
            for p in self.mods_dir.iterdir():
                if p.is_file() and p.suffix.lower() == ".data":
                    st = p.stat()
                    snap[p.name] = (st.st_size, st.st_mtime_ns)
        return snap

    def poll_once(self) -> bool:
        """Check the folder once. Returns True if it took action.

        The first poll always syncs, so a watcher started over an
        already populated folder applies what is there. After a
        change is handled, the snapshot moves on even if the handler
        reported a problem: the problem is in the log, and the same
        folder contents are not retried until they change again.
        """
        snap = self._take_snapshot()
        if self._snapshot is not None and snap == self._snapshot:
            return False
        self._snapshot = snap
        if snap:
            result = self.handler.apply([self.mods_dir])
            self.handler.log(
                f"watcher: mods folder changed ({len(snap)} "
                f"payload(s)); apply {'ok' if result.ok else 'failed'}"
                f": {result.message}")
        else:
            result = self.handler.restore()
            self.handler.log(
                f"watcher: mods folder is empty; restore "
                f"{'ok' if result.ok else 'failed'}: {result.message}")
        return True

    def run(self, stop_event=None, max_polls=None) -> int:
        """Poll until stopped. Returns the number of polls run."""
        polls = 0
        try:
            while True:
                self.poll_once()
                polls += 1
                if max_polls is not None and polls >= max_polls:
                    break
                if stop_event is not None and stop_event.is_set():
                    break
                time.sleep(self.interval)
        except KeyboardInterrupt:
            pass
        return polls
