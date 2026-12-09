#!/usr/bin/env python3
"""Entry point: python sf.py <command> ...  (see README.md or `python sf.py --help`)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from factory.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
