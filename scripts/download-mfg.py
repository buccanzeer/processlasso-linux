#!/usr/bin/env python3
"""Install the pinned user MFG runtime through the shared setup API (MFGUI01).

This command reports the verified DLL path and uses the same bounded,
checksum-validated installer as Game Mode MFG setup.
"""
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from mfg_runtime import ensure_runtime


def main():
    """Print the installed verified DLL path or exit with a setup error."""
    try:
        print(ensure_runtime())
    except (OSError,ValueError) as exc:
        raise SystemExit(f'MFG setup failed: {exc}') from exc


if __name__ == '__main__':
    main()
