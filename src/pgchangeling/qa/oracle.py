"""Run generated cases on the original (the oracle) and on the port.

Each case is called on the Python original inside the existing :class:`~pgchangeling.Recorder`,
so the tape it writes is the same kind ``pgchangeling record`` writes. The tape is then
replayed on the port through an :class:`~pgchangeling.Adapter`. Cases that belong to one
sequence (a use case, a walk through a state machine) run in order on a fresh copy of the
original's modules and on a fresh port process, so state from one sequence never leaks into
the next.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import signal
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pgchangeling import Adapter, Call, Recorder, Result, load_tape, replay, save_tape
from pgchangeling.qa.model import FAMILY_OF, Metric, QAContext, Side, TechniqueResult
from pgchangeling.qa.spec import Spec


@dataclass
class Case:
    fn: str
    args: list[Any] = field(default_factory=list)
    kwargs: dict[str, Any] = field(default_factory=dict)
    label: str = ""
    expect: str = ""  # result | error | error:TypeName; empty: no expectation
    seq: int = -1  # cases sharing a non-negative seq run in order, from a fresh state

    def request(self) -> dict[str, Any]:
        return {"fn": self.fn, "args": self.args, "kwargs": self.kwargs}


@dataclass
class Recording:
    calls: list[Call] = field(default_factory=list)
    cases: list[Case] = field(default_factory=list)  # the case behind each call
    groups: list[tuple[int, int]] = field(default_factory=list)  # [start, end) of a sequence
    skipped: list[tuple[Case, str]] = field(default_factory=list)  # not recorded, and why
    # Not representable in a tape (JSON has no inf, NaN or bytes): excluded, and listed.
    excluded: list[Case] = field(default_factory=list)
    expect_failed: list[tuple[Case, str]] = field(default_factory=list)


class _OracleTimeout(BaseException):
    """Raised inside a slow call on the original; a BaseException so the recorder does not
    keep it as the call's outcome."""


@contextlib.contextmanager
def _time_limit(seconds: float) -> Iterator[None]:
    usable = hasattr(signal, "setitimer") and seconds > 0
    try:
        import threading
        usable = usable and threading.current_thread() is threading.main_thread()
    except Exception:  # pragma: no cover
        usable = False
    if not usable:
        yield
        return

    def boom(signum: int, frame: Any) -> None:
        raise _OracleTimeout()

    old = signal.signal(signal.SIGALRM, boom)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


@contextlib.contextmanager
def original_on_path(spec: Spec) -> Iterator[None]:
    where = str((spec.root / spec.package.original_path).resolve())
    added = where not in sys.path
    if added:
        sys.path.insert(0, where)
    try:
        yield
    finally:
        if added:
            with contextlib.suppress(ValueError):
                sys.path.remove(where)


def _modules(fns: Sequence[str]) -> list[str]:
    out: list[str] = []
    for fn in fns:
        m = fn.partition(":")[0]
        if m and m not in out:
            out.append(m)
    return out


def _resolve(target: str) -> Any:
    module, _, qual = target.partition(":")
    obj: Any = importlib.import_module(module)
    for part in qual.split("."):
        obj = getattr(obj, part)
    return obj


def outcome_matches(expect: str, call: Call) -> bool:
    if not expect:
        return True
    if expect == "result":
        return call.error is None
    if expect == "error":
        return call.error is not None
    if expect.startswith("error:"):
        return call.error == expect.partition(":")[2]
    return False


def describe(call: Call) -> str:
    return f"error {call.error}" if call.error else "a result"


def record(spec: Spec, cases: Sequence[Case], *, time_limit_s: float = 10.0) -> Recording:
    """Call every case on the original and keep what the recorder kept."""
    rec = Recording()
    targets = list(dict.fromkeys([*spec.targets, *(c.fn for c in cases)]))
    # Groups: consecutive cases with the same non-negative seq; a lone case is its own.
    batches: list[list[Case]] = []
    for c in cases:
        if batches and c.seq >= 0 and batches[-1][0].seq == c.seq:
            batches[-1].append(c)
        else:
            batches.append([c])
    with original_on_path(spec):
        for batch in batches:
            fresh = batch[0].seq >= 0
            if fresh:
                for m in _modules(targets):
                    if m in sys.modules:
                        importlib.reload(sys.modules[m])
            start = len(rec.calls)
            with Recorder(targets) as r:
                for case in batch:
                    before = len(r.calls)
                    try:
                        fn = _resolve(case.fn)
                    except (ImportError, AttributeError) as exc:
                        rec.skipped.append((case, f"cannot resolve {case.fn}: {exc}"))
                        continue
                    try:
                        with _time_limit(time_limit_s):
                            fn(*case.args, **case.kwargs)
                    except _OracleTimeout:
                        rec.skipped.append((case, f"the original took over {time_limit_s:g}s"))
                        continue
                    except Exception:
                        pass
                    if len(r.calls) == before:
                        rec.excluded.append(case)
                        continue
                    call = r.calls[-1]
                    rec.calls.append(call)
                    rec.cases.append(case)
                    if not outcome_matches(case.expect, call):
                        rec.expect_failed.append(
                            (case, f"spec expects {case.expect}, the original gave "
                                   f"{describe(call)}"))
            if fresh and len(rec.calls) > start:
                rec.groups.append((start, len(rec.calls)))
    return rec


def tape_path(ctx: QAContext, tid: str) -> Path:
    return ctx.tape_dir / f"{tid}.jsonl"


def save(ctx: QAContext, tid: str, rec: Recording) -> Path:
    path = tape_path(ctx, tid)
    path.parent.mkdir(parents=True, exist_ok=True)
    save_tape(path, rec.calls)
    seq = path.with_suffix(".seq.json")
    if rec.groups:
        seq.write_text(json.dumps({"groups": rec.groups}) + "\n", encoding="utf-8")
    elif seq.exists():
        seq.unlink()
    return path


def load_groups(tape: Path) -> list[tuple[int, int]]:
    seq = tape.with_suffix(".seq.json")
    if not seq.exists():
        return []
    return [(int(a), int(b)) for a, b in json.loads(seq.read_text(encoding="utf-8"))["groups"]]


def compare(calls: Sequence[Call], ctx: QAContext, groups: Sequence[tuple[int, int]] = (),
            *, timeout_s: float = 30.0, cmd: Sequence[str] | None = None,
            cwd: Path | None = None) -> list[Result] | None:
    """Replay ``calls`` on the port; None when there is no port to replay on.

    Calls inside a group replay on a fresh port process, in order; the rest share one.
    ``cmd`` and ``cwd`` replace the context's port command and folder (the installed
    artifact is replayed that way).
    """
    argv = list(cmd) if cmd is not None else ctx.port_cmd
    if not argv:
        return None
    adapter = Adapter(argv, cwd=cwd or ctx.root, timeout_s=timeout_s)
    in_group: set[int] = set()
    for a, b in groups:
        in_group.update(range(a, b))
    out: list[Result | None] = [None] * len(calls)
    loose = [i for i in range(len(calls)) if i not in in_group]
    if loose:
        for i, r in zip(loose, replay([calls[i] for i in loose], adapter), strict=True):
            out[i] = r
    for a, b in groups:
        for i, r in zip(range(a, b), replay(list(calls[a:b]), adapter), strict=True):
            out[i] = r
    return [r for r in out if r is not None]


def replay_tape(tape: Path, ctx: QAContext) -> list[Result] | None:
    return compare(load_tape(tape), ctx, load_groups(tape))


def rel(ctx: QAContext, path: Path) -> str:
    try:
        return path.resolve().relative_to(ctx.root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def finish(tid: str, ctx: QAContext, rec: Recording, results: list[Result] | None, *,
           bar: str, notes: Sequence[str] = (), metric: Metric | None = None,
           side: Side = "both", generated: int | None = None) -> TechniqueResult:
    """The technique's result: every generated case recorded, met its expectation and
    matched on the port."""
    path = save(ctx, tid, rec)
    n = (generated if generated is not None else
         len(rec.calls) + len(rec.skipped) + len(rec.excluded)) - len(rec.excluded)
    lines = list(notes)
    if rec.excluded:
        shown = ", ".join(f"{c.fn} {c.label}" for c in rec.excluded[:3])
        lines.append(f"{len(rec.excluded)} case(s) excluded because the original's arguments "
                     f"or result cannot be written to a JSON tape (inf, NaN, bytes, objects): "
                     f"{shown}" + (" ..." if len(rec.excluded) > 3 else ""))
    if results is None:
        lines.append("no port command was given, so nothing was replayed; the bar needs "
                     "the port")
        passed = 0
    else:
        passed = sum(1 for r in results if r.ok)
        bad = [r for r in results if not r.ok]
        for r in bad[:5]:
            lines.append(f"mismatch {r.call.fn} args {json.dumps(r.call.args)[:60]}: "
                         f"{r.kind} {r.detail}".rstrip())
        if len(bad) > 5:
            lines.append(f"and {len(bad) - 5} more mismatch(es)")
    for case, why in rec.skipped[:5]:
        lines.append(f"not recorded: {case.fn} {case.label}: {why}")
    for case, why in rec.expect_failed[:5]:
        lines.append(f"spec disagrees with the original: {case.fn} {case.label}: {why}")
    bad_expect = {id(c) for c, _ in rec.expect_failed}
    if results is not None and bad_expect:
        passed -= sum(1 for r, c in zip(results, rec.cases, strict=True)
                      if r.ok and id(c) in bad_expect)
    ok = (results is not None and n > 0 and passed == n and not rec.skipped)
    if n == 0:
        lines.append("no cases were generated")
    return TechniqueResult(
        id=tid, family=FAMILY_OF[tid], side=side, cases=n, passed=passed,
        tape=rel(ctx, path), metric=metric or Metric(name="cases matching the original",
                                                     hit=passed, total=n),
        bar=bar, ok=ok, notes="\n".join(lines))


__all__ = ["Case", "Recording", "compare", "finish", "load_groups", "original_on_path",
           "outcome_matches", "record", "rel", "replay_tape", "save", "tape_path"]
