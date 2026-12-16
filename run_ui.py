"""Entrypoint script for launching the automation-suite operational UI and API server."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())
