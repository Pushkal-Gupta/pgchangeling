"""Record a tape while a test suite runs, in the target project's own Python:

    python -m pgchangeling --tape calls.jsonl --target pkg.mod:fn \\
        [--state pkg.mod:GLOBAL] [--coverage] -- -q tests/

Runs `pytest.main` with the arguments after `--` inside a `Recorder`. PGchangeling and
pytest must be importable in that interpreter (for example `pip install pgchangeling` in the
project's virtual environment). `pgchangeling record ...` does the same.
"""

from __future__ import annotations

import argparse
import sys
from contextlib import AbstractContextManager, nullcontext
from typing import Any

from pgchangeling import Recorder, save_tape
from pgchangeling.cover import (
    CoverageMissing,
    CoverageProbe,
    coverage_path,
    scope_of,
    write_report,
)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    rest: list[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, rest = argv[:i], argv[i + 1:]
    p = argparse.ArgumentParser(prog="python -m pgchangeling")
    p.add_argument("--tape", required=True)
    p.add_argument("--target", action="append", required=True,
                   help="module:qualname of a function to record (repeatable)")
    p.add_argument("--state", action="append", default=[],
                   help="module:NAME of a global to keep with each call (repeatable)")
    p.add_argument("--coverage", action="store_true",
                   help="also measure branch coverage of the target modules inside recorded "
                        "calls, into <tape>.coverage.json (needs coverage.py)")
    p.add_argument("--cover", action="append", default=[],
                   help="another module or package to measure with --coverage (repeatable)")
    args = p.parse_args(argv)
    probe = None
    if args.coverage:
        try:
            probe = CoverageProbe([*scope_of(args.target), *args.cover])
        except CoverageMissing as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    import pytest

    rec = Recorder(args.target, state=args.state, around=probe.during if probe else None)
    importing: AbstractContextManager[Any] = probe.during() if probe else nullcontext()
    with importing:  # the import runs the module's top level: count it
        rec.__enter__()
    try:
        code = pytest.main(rest)
    finally:
        rec.__exit__(None, None, None)
    save_tape(args.tape, rec.calls)
    print(f"recorded {len(rec.calls)} call(s), skipped {rec.skipped} that do not fit in "
          f"JSON; pytest exit {int(code)}", file=sys.stderr)
    if probe:
        report = probe.report()
        write_report(coverage_path(args.tape), report)
        print(f"coverage: lines {report['lines'][0]} of {report['lines'][1]}, branches "
              f"{report['branches'][0]} of {report['branches'][1]}; wrote "
              f"{coverage_path(args.tape)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
