"""A build-time check that a port's Unicode behaviour is the reference Python's.

A port that takes its case mapping, normalisation, digits or whitespace from its own
language (Rust std, Go's unicode package, ICU in Node) follows that language's Unicode
version, and its answers change with the toolchain that builds it. The audit found ports on
Unicode 17 judged against a Python on Unicode 16 or 15, visible only where a character is
new or changed.

The check sweeps code points through every text parameter of the spec's functions,
records the reference Python's answers and replays them on the port. Each code point
where they differ is listed with what the reference Python's `unicodedata` says of it; a
code point unassigned in the reference but answered as a character by the port is the
sign of a newer table. It fails on any difference, when the running Python's Unicode is
not the expected one, and when the port's README does not name that Unicode version.

The fix is always the same: generate the port's tables from the reference Python's
`unicodedata`, never from the target's standard library or ICU.
"""

from __future__ import annotations

import time
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from pgchangeling import Adapter, replay
from pgchangeling.fresh import (
    Item,
    Spec,
    _answer,
    _base,
    _original,
    record,
    reference,
    sweep_calls,
    sweep_points,
)


class UnicodeReport(BaseModel):
    spec: str
    reference: dict[str, Any]
    expect_unicode: str | None
    sweep: str
    calls: int
    calls_by_fn: dict[str, int]
    differing_by_fn: dict[str, int]
    unassigned_in_reference: int
    differences: list[dict[str, Any]]
    verdict: str
    reasons: list[str]
    seconds: float


def run_unicode_check(spec: Spec, adapter: Adapter, *, sweep: str = "default",
                      expect_unicode: str | None = None, readme: Path | None = None,
                      exact: bool = False, window: int = 256, chunk: int = 20_000,
                      listed: int = 5000, only: list[str] | None = None,
                      progress: Callable[[str], None] | None = None) -> UnicodeReport:
    import random

    started = time.monotonic()
    points = sweep_points(sweep)
    ref = reference()
    calls = 0
    by_fn: dict[str, int] = {}
    differing: dict[str, int] = {}
    unassigned = 0
    diffs: list[dict[str, Any]] = []

    def flush(batch: list[Item]) -> None:
        nonlocal calls, unassigned
        recorded = record([(it.target, it.args, it.kwargs) for it in batch],
                          caller_frames=spec.caller_frames)
        kept = [(it, c) for it, c in zip(batch, recorded, strict=True) if c is not None]
        results = replay([c for _, c in kept], adapter, exact=exact, window=window)
        for (it, _), r in zip(kept, results, strict=True):
            calls += 1
            by_fn[it.target] = by_fn.get(it.target, 0) + 1
            if r.ok:
                continue
            differing[it.target] = differing.get(it.target, 0) + 1
            ch = chr(it.cp or 0)
            new = unicodedata.category(ch) == "Cn"
            unassigned += new
            if len(diffs) < listed:
                diffs.append({"fn": it.target, "code_point": f"U+{it.cp or 0:04X}",
                              "category_in_reference": unicodedata.category(ch),
                              "name_in_reference": unicodedata.name(ch, ""),
                              "unassigned_in_reference": new, "args": r.call.args,
                              "kwargs": r.call.kwargs, "original": _original(r.call),
                              "port": _answer(r)})
        if progress:
            progress(f"{calls:,} calls, {sum(differing.values()):,} differ")

    batch: list[Item] = []
    for fn in spec.functions:
        if only and fn.target not in only:
            continue
        base = _base(fn, random.Random(f"unicode:{fn.target}"))
        for item in sweep_calls(fn, base, points):
            batch.append(item)
            if len(batch) >= chunk:
                flush(batch)
                batch = []
    if batch:
        flush(batch)

    reasons: list[str] = []
    total = sum(differing.values())
    if total:
        reasons.append(f"{total:,} swept call(s) differ from Python {ref['python']} "
                       f"(Unicode {ref['unicode']}), {unassigned:,} on code points that "
                       "Unicode version leaves unassigned")
    if expect_unicode and expect_unicode != ref["unicode"]:
        reasons.append(f"the reference Python has Unicode {ref['unicode']}, not the expected "
                       f"{expect_unicode}: run the check under the Python the README names")
    if readme is not None:
        text = readme.read_text(encoding="utf-8") if readme.exists() else ""
        if ref["unicode"] not in text and ref["unicode"].removesuffix(".0") not in text:
            reasons.append(f"the README ({readme.name}) does not name Unicode "
                           f"{ref['unicode']}, the version the port must follow")
    if calls == 0:
        reasons.append("no text parameter to sweep: give a Fn a str domain or a sweep")
    return UnicodeReport(
        spec=spec.path.name, reference=ref, expect_unicode=expect_unicode, sweep=sweep,
        calls=calls, calls_by_fn=by_fn, differing_by_fn=differing,
        unassigned_in_reference=unassigned, differences=diffs,
        verdict="fail" if reasons else "pass", reasons=reasons,
        seconds=round(time.monotonic() - started, 1))


def summary(report: UnicodeReport, show: int = 10) -> list[str]:
    ref = report.reference
    out = [f"unicode check: {report.calls:,} swept calls, Python {ref['python']} "
           f"(Unicode {ref['unicode']})"]
    for fn, n in report.differing_by_fn.items():
        out.append(f"  {fn}: {n:,} code point call(s) differ")
    for d in report.differences[:show]:
        out.append(f"    {d['code_point']} ({d['category_in_reference']}"
                   + (", unassigned in the reference" if d["unassigned_in_reference"] else "")
                   + f") {d['fn']}: original {d['original']} port {d['port']}")
    out.append(f"verdict: {report.verdict}" + (f" ({'; '.join(report.reasons)})"
                                                if report.reasons else ""))
    return out
