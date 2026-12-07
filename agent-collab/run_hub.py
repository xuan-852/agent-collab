"""Entrypoint script for pm2 or standalone execution of the collab hub."""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

bin_dir = str(ROOT / "bin")
if bin_dir not in os.environ.get("PATH", ""):
    os.environ["PATH"] = f"{bin_dir};{os.environ.get('PATH', '')}"

from hub.server import main  # noqa: E402

if __name__ == "__main__":
    main()
