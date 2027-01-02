"""ForgeHand: background handler for Assassin's Creed Syndicate.

forgeprobe reads and writes the .forge container and the resource
containers inside it. This package is the product layer on top:
hash-pinned backups, a journal, rebuild-from-vanilla applies with
load-order merging, restore, and a plain language log.

Syndicate only. One handler instance covers one forge file inside
one game folder.
"""
__version__ = "1.2.0"
