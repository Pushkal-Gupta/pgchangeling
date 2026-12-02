"""Record a tape while a test suite runs, in the target project's own Python:

    python -m shapeshifter --tape calls.jsonl --target pkg.mod:fn \\
        [--state pkg.mod:GLOBAL] -- -q tests/

Runs `pytest.main` with the arguments after `--` inside a `Recorder`. Shapeshifter and
pytest must be importable in that interpreter (for example `pip install shapeshifter` in the
project's virtual environment). `shapeshifter record ...` does the same.
"""

from __future__ import annotations

import argparse
import sys

from shapeshifter import Recorder, save_tape


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    rest: list[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, rest = argv[:i], argv[i + 1:]
    p = argparse.ArgumentParser(prog="python -m shapeshifter")
    p.add_argument("--tape", required=True)
    p.add_argument("--target", action="append", required=True,
                   help="module:qualname of a function to record (repeatable)")
    p.add_argument("--state", action="append", default=[],
                   help="module:NAME of a global to keep with each call (repeatable)")
    args = p.parse_args(argv)
    import pytest

    with Recorder(args.target, state=args.state) as rec:
        code = pytest.main(rest)
    save_tape(args.tape, rec.calls)
    print(f"recorded {len(rec.calls)} call(s), skipped {rec.skipped} that do not fit in "
          f"JSON; pytest exit {int(code)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
