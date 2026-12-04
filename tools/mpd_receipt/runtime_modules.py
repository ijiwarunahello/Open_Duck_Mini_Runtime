"""The Runtime's pure modules, loaded by file path.

`import mini_bdx_runtime...` runs the package's __init__, which imports onnxruntime and the
hardware drivers. The booth laptop needs only the limits and the arbiter, so it loads
network_commands.py and command_ramp.py directly (numpy is their only dependency).
"""

from __future__ import annotations

import importlib.util
import os
import sys

RUNTIME_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "mini_bdx_runtime", "mini_bdx_runtime")


def _load(name: str):
    key = f"_duck_runtime_{name}"
    if key in sys.modules:
        return sys.modules[key]
    spec = importlib.util.spec_from_file_location(key, os.path.join(RUNTIME_DIR, f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    spec.loader.exec_module(module)
    return module


network_commands = _load("network_commands")
command_ramp = _load("command_ramp")
