#!/usr/bin/env python3
"""Reusable desktop example: scheduling and desktop/multimedia capabilities.

Defaults to a preview. Pass --dry-run=false to save to the specified config.
All trailing kernel-config.py options override these defaults.
"""

import runpy
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "kernel-config.py"

# Hardware selection, CPU count, boot/storage support and additional application
# profiles belong to the caller's target configuration, not the test machine.
OPTIONS = (
    "--dry-run",
    "--strict",
    "--optimization-profile=desktop",
    "--applications=desktop,multimedia",
)

if __name__ == "__main__":
    sys.argv[1:1] = OPTIONS
    runpy.run_path(str(SCRIPT), run_name="__main__")
