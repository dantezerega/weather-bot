"""Kalshi daily-high-temperature nowcasting bot."""
from __future__ import annotations

import os
import subprocess

__version__ = "0.4.0-phase2"


def git_revision(default: str = "unknown") -> str:
    """Short commit of the running checkout, for the health endpoint. Best effort: a
    deployment from a tarball has no git, and that is not an error."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        out = subprocess.run(["git", "-C", root, "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or default
    except Exception:                                             # noqa: BLE001
        return default
