"""Launcher principale di GameSaveVault (avvio diretto GUI tramite pyw.exe / pythonw.exe senza terminale)."""

import os
import sys
from pathlib import Path

sys.dont_write_bytecode = True
os.chdir(Path(__file__).resolve().parent)

from app import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
