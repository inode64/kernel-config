#!/usr/bin/env python3
"""make olddefconfig for the fixture trees: it applies what the environment asks and resolves no dependency."""

import os
import signal
import sys
from pathlib import Path

with open(os.environ["MAKE_LOG"], "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\n")
p = Path(next(arg.split("=", 1)[1] for arg in sys.argv[1:] if arg.startswith("KCONFIG_CONFIG=")))
Path(str(p) + ".old").write_text(p.read_text())
if os.environ.get("FAIL_MAKE"):
    p.write_text("CONFIG_PARTIAL=y\n")
    sys.exit(24)
for sym in os.environ.get("DROP_SYMBOLS", "").split():
    lines = [
        line
        for line in p.read_text().splitlines()
        if not line.startswith("CONFIG_" + sym + "=") and line != "# CONFIG_" + sym + " is not set"
    ]
    p.write_text("\n".join(lines) + "\n# CONFIG_" + sym + " is not set\n")
for sym in os.environ.get("REMOVE_SYMBOLS", "").split():
    # Like DROP_SYMBOLS, but the symbol vanishes entirely (its prompt disappeared).
    lines = [
        line
        for line in p.read_text().splitlines()
        if not line.startswith("CONFIG_" + sym + "=") and line != "# CONFIG_" + sym + " is not set"
    ]
    p.write_text("\n".join(lines) + "\n")
for pair in os.environ.get("DEFAULT_ON", "").split():
    # CHILD:PARENT, a child with "default y" that only exists while its parent is on.
    child, parent = pair.split(":")
    lines = p.read_text().splitlines()
    if "CONFIG_" + parent + "=y" not in lines:
        lines = [line for line in lines if "CONFIG_" + child not in line.replace("=", " ").split()]
    elif not any("CONFIG_" + child in line.replace("=", " ").split() for line in lines):
        lines.append("CONFIG_" + child + "=y")
    p.write_text("\n".join(lines) + "\n")
for sym in os.environ.get("LIMIT_TO_MODULE", "").split():
    # A tristate whose dependency is a module cannot be built in.
    p.write_text(p.read_text().replace("CONFIG_" + sym + "=y\n", "CONFIG_" + sym + "=m\n"))
if os.environ.get("CHANGE_ORIGINAL"):
    Path(os.environ["ORIGINAL_CONFIG"]).write_text("CONFIG_EDITED_EXTERNALLY=y\n")
if os.environ.get("DELETE_TEMP"):
    p.unlink()
if os.environ.get("SIGNAL_PARENT"):
    os.kill(os.getppid(), signal.SIGTERM)
