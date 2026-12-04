"""Time one call on the original in its own process (security probes).

Reads one JSON object from stdin: ``{"path": "...", "fn": "module:qualname", "args": [...],
"kwargs": {...}}``, makes the call, and prints ``{"elapsed": seconds, "error": TypeName or
null}``. The caller enforces the time limit and reads peak memory from ``os.wait4``.
"""

from __future__ import annotations

import importlib
import json
import sys
import time
from typing import Any


def main() -> int:
    req = json.loads(sys.stdin.read())
    sys.path.insert(0, req["path"])
    module, _, qual = req["fn"].partition(":")
    fn: Any = importlib.import_module(module)
    for part in qual.split("."):
        fn = getattr(fn, part)
    error = None
    start = time.perf_counter()
    try:
        fn(*req.get("args", []), **req.get("kwargs", {}))
    except Exception as exc:
        error = type(exc).__name__
    elapsed = time.perf_counter() - start
    sys.stdout.write(json.dumps({"elapsed": elapsed, "error": error}) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
