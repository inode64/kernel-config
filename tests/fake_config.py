#!/usr/bin/env python3
"""scripts/config for the fixture trees: it edits the file and checks no symbol."""

import os
import sys
from pathlib import Path

# The first 6.12 releases only accept --file as the first argument.
if sys.argv[1] != "--file":
    sys.exit("bad command: --file")
if "--keep-case" in sys.argv:
    sys.argv.remove("--keep-case")
else:
    sys.argv[4] = sys.argv[4].upper()
p = Path(sys.argv[2])
op, sym = sys.argv[3:5]
if os.environ.get("FAIL_CONFIG") == sym:
    sys.exit(23)
key = "CONFIG_" + sym
value = "y" if op == "--enable" else "n" if op == "--disable" else "m" if op == "--module" else sys.argv[5]
lines = [
    line for line in p.read_text().splitlines() if not line.startswith(key + "=") and line != "# " + key + " is not set"
]
lines.append("# " + key + " is not set" if value == "n" else key + "=" + value)
p.write_text("\n".join(lines) + "\n")
