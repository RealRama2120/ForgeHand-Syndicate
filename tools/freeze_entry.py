"""Entry point for the frozen standalone program (PyInstaller).

The command line lives in forgehand.cli; this file only exists so
the freezer has a plain script to start from.

The freeze itself is run by the Windows build workflow, which is
the source of truth for its options. In short, the workflow runs
PyInstaller roughly as:

    python -m PyInstaller --noconfirm --onedir --name forgehand \
        --paths src --manifest tools/forgehand.manifest \
        --add-binary "lzo999.exe;." --add-binary "<lzo dll>;." \
        tools/freeze_entry.py

The manifest file matters: it is what makes the frozen program
long path aware on Windows. See docs/WINDOWS_HELPER.md.
"""
from forgehand.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
