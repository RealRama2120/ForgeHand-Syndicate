"""Temporary diagnostic for the Windows CI setup failures.

Prints the facts around a fresh fixture setup: the paths
involved, the in-place check result, and what is actually
in the game folder afterwards. Always passes; the CI log
is the output. Delete once the cause is known.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_setup import SetupCase, FORGE_REL  # noqa: E402
from forgehand import firstrun  # noqa: E402


class DiagWindows(SetupCase):
    def test_diag(self):
        game = self.make_game()
        self.plant_game_link()
        print("DIAG platform:", sys.platform)
        print("DIAG base:", repr(str(self.base)))
        print("DIAG game:", repr(str(game)))
        print("DIAG in_place:",
              firstrun._program_in_place(self.base, game))
        print("DIAG same_path:",
              firstrun._same_recorded_path(
                  str(self.base),
                  str(Path(game) / firstrun.PROGRAM_FOLDER_NAME)))
        result = self.setup(game)
        print("DIAG result.ok:", result.ok)
        print("DIAG result.message:", result.message)
        print("DIAG game entries:",
              sorted(p.name for p in game.iterdir()))
        target = game / "forgehand"
        print("DIAG target exists:", target.exists(),
              "is_dir:", target.is_dir())
        print("DIAG tmp entries:",
              sorted(p.name for p in self.tmp.iterdir()))
        self.assertTrue(True)


if __name__ == "__main__":
    unittest.main()
