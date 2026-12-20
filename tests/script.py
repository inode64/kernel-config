"""kernel-config.py as a module: its file name is not one Python can import."""

import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "kernel-config.py"

spec = importlib.util.spec_from_file_location("kernel_config", SCRIPT)
if spec is None or spec.loader is None:
    raise ImportError(f"cannot load {SCRIPT}")
kernel_config = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kernel_config)
