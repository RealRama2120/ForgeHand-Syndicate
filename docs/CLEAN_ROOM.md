# Clean-room rules

This project is an independent implementation. The point of the
record below is that originality here is provable, not just
claimed.

## Rules

1. No code is copied from any other tool or mod. That includes
   AnvilToolkit, ACExplorer, the Wildlands documentation project's
   tooling, the Rust `anvil_formats` crate, the `acs-anvil-research`
   repo, and any other project named in the research notes.
2. No code is taken from decompiled or leaked material either.
3. Public sources may be used for format facts only. A format fact is a
   thing a file format needs for interoperability: a magic value, an
   offset, a field size, which compression a block uses. Facts are not
   code and they are not optional - a reader has to match the real file.
4. Every format fact we actually use gets a line in
   `research/PROVENANCE.md`: the fact, where it was published, and where
   it is used here. If a fact is not in that log, it does not go in code.
5. Facts we work out ourselves from real file bytes are logged the same
   way, marked as observed.
6. All code here is written from scratch, from the logged facts and from
   observed bytes, in this project's own structure. Function names,
   layout, and package format are our own.
7. Do not copy another tool's user interface, step order, names, or
   package format, even where the function is similar.

## What is different here

The existing tools already unpack and repack `.forge` files by hand in a
GUI. Rebuilding that, the same way, would be pointless even if it were
clean. The work in this project is the automation layer they do not
have:

- runs from a command line, no manual GUI steps
- journaled installs that can be rolled back
- rebuilds from the original files every time, hash-checked
- handles several mods at once and flags conflicts inside one archive
- installs as a normal mod in Vortex, with no extension and no
  manager integration to maintain

That layer is designed here, from the requirements in `docs/PLAN.md`,
not adapted from any other tool's design.

## Audit of the code written so far (2026-12-30)

Checked by hand, file by file:

- `src/forgeprobe/probe.py` - standard library only (`hashlib`,
  `struct`, `dataclasses`, `pathlib`). Computes size, a streaming
  SHA-256, and hex/ascii dumps of the first and last bytes. There is no
  format logic in it: no magic values, no offsets, no field names from
  any spec. Window sizes (256 and 64 bytes) are round numbers picked
  here.
- `src/forgeprobe/cli.py` - an `argparse` front end for the probe.
  Stock argument-parsing code, nothing format-specific.
- `src/forgeprobe/__init__.py`, `__main__.py` - version string and a
  two-line entry point.
- `tests/test_probe.py` - tests written against the probe's own
  behaviour, using made-up byte strings.

Verdict: nothing in `src/` or `tests/` is copied from the projects
named above. At this point the code does not implement any part of the
`.forge` format at all, which makes the verdict easy to check.

## Writing style (docs and code)

- No em dashes. Use a hyphen, a comma, or rewrite the sentence.
- Writing stays plain and short: filler phrases, padded
  explanations, and long doc headers are avoided.
- Comments stay short, and are used where the code is not obvious
  on its own.
- No credits or bylines inside repo files. Credit for this project is
  handled on the mod page when it publishes, nowhere in the code or
  docs.
