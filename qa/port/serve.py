"""The adapter for pgchangeling's release tests: one JSON request per line on stdin, one
answer per line on stdout (the protocol in the README).

A request names a function of the oracle, ``documented:<name>``; it is answered by the
function of the same name in units.py, which calls the real pgchangeling. In this
repository the pgchangeling under test is the one in ../../src (so a mutant made in a copy
of the tree is the one that runs); copied next to an installed wheel, it is the installed
package.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parent.parent / "src"
if (SRC / "pgchangeling" / "__init__.py").is_file():
    sys.path.insert(0, str(SRC))
sys.path.insert(0, str(HERE))

import units  # noqa: E402


def answer(line: str) -> dict[str, object]:
    try:
        req = json.loads(line)
    except ValueError:
        return {"unsupported": True}
    module, _, name = str(req.get("fn", "")).partition(":")
    fn = getattr(units, name, None) if module == "documented" else None
    if fn is None or name.startswith("_"):
        return {"unsupported": True}
    try:
        return {"result": fn(*req.get("args", []), **req.get("kwargs", {}))}
    except Exception as exc:  # noqa: BLE001 - every exception is an answer
        return {"error": type(exc).__name__}


def main() -> None:
    for line in sys.stdin:
        if line.strip():
            sys.stdout.write(json.dumps(answer(line)) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
