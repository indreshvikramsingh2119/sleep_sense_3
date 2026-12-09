from __future__ import annotations

import os
import sys
from pathlib import Path


def get_app_root() -> Path:
    """Return the base directory that contains bundled app resources."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parents[2]






def get_resource_path(*parts: str) -> str:
    """Build an absolute path to a bundled resource."""
    return str(get_app_root().joinpath(*parts))
