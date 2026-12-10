"""The fresh-input differential stage: test a port on inputs its builder never chose.

A port's own tapes come from generators its builder wrote, so they share the builder's
blind spots. The 2026-12-10 audit found real bugs in two ports that passed every tape and a
reviewed mutation score, all where Python's own behaviour decides the answer. This stage
checks a port on calls nobody tuned it on:

1. **A spec, not the builder's tapes.** A Python file lists the original's public
   functions (`Fn`) with the domain of each parameter (`probes.DOMAINS`) and, where the
   domain is richer than that (a version string, a graph), a generator of valid inputs.
   It is written from the original's documentation and the adapter protocol only.
2. **New seeds.** Random valid inputs from a seed chosen at run time (or given, to repeat
   a run), printed with the report.
3. **The probe library** (`probes.py`) on every parameter: the int digit limit, floats at
   the limits and signed zero, Unicode digits, whitespace and case, dict order, recursion
   depth, empty, negative and wrong types.
4. **A code point sweep** of every text parameter: each code point alone, so a table from
   another Unicode version shows up as the code points it moves.
5. **Recorded in the reference Python**, the one this command runs under, through the
   `Recorder`'s own wrapper, at the depth the port's tapes were recorded at: a target
   called from a script's top level, or `CALLER_FRAMES` frames below it when the spec says
   so (a recording script that calls each target from its `main()` sets 1). Each call runs
   in a thread with a large stack, with the recursion limit moved by exactly the frames
   this harness adds, so recursion limits are hit where the tapes hit them.
6. **Replayed on the port** with the replay's own equivalence (or `exact`).
7. **Every disagreement grouped** by function, input class and kind, with a minimal
   reproducer found by shrinking the input while the disagreement stays, and checked for
   an original that disagrees with itself: the call is recorded again in fresh processes
   with other hash seeds and memory layouts. Where the original varies and the port gives
   one of its answers, the group is explained.

The stage passes only when every disagreement group is explained (by that check, or by a
person in an explanations file with a reason), the agreement is at least `min_agreement`
and at least `min_calls` calls ran. Agreement is reported with a Wilson 95% interval.
"""

from __future__ import annotations

import importlib.util
import json
import math
import os
import random
import subprocess
import sys
import threading
import time
import types
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from pgchangeling import Adapter, Call, Recorder, Result, _judge, _plain, _resolve, replay
from pgchangeling.probes import default_value, domains, probes_for, random_value, wrong_types

Args = tuple[list[Any], dict[str, Any]]


@dataclass
class Fn:
    """One public function of the original, as the spec describes it.

    `target` is `module:qualname`, the name the tape and the adapter use. `params` gives the
    domain of each positional parameter, `kwargs` of each keyword one (each is passed in
    about half the random calls). `gen(rng)` returns `(args, kwargs)` of a valid call where
    the domains say too little; `probes()` yields `(name, args, kwargs)` for edge cases of
    the library's own; `sweep(ch)` yields `(args, kwargs)` that put the character `ch` where
    the library reads text (default: each text parameter of `base` in turn); `base` is the
    valid call the shared probes are placed into (default: `gen`'s first call, else a plain
    value per parameter)."""

    target: str
    params: list[str] = field(default_factory=list)
    kwargs: dict[str, str] = field(default_factory=dict)
    gen: Callable[[random.Random], Args] | None = None
    probes: Callable[[], Iterable[tuple[str, list[Any], dict[str, Any]]]] | None = None
    sweep: Callable[[str], Iterable[Args]] | None = None
    base: Args | None = None
    shared_probes: bool = True


@dataclass
class Spec:
    path: Path
    functions: list[Fn]
    # Frames between a script's top level and the Recorder's wrapper when the port's tapes
    # were recorded: 0 for a target called from the top level, 1 from a `main()`.
    caller_frames: int = 0


@dataclass
class FreshSettings:
    seed: int | None = None
    calls_per_fn: int = 2000
    sweep: str = "default"  # none | default | full | <hex>-<hex>
    exact: bool = False
    layouts: int = 4
    timeout: float = 30.0
    window: int = 256
    chunk: int = 20_000
    min_calls: int = 10_000
    min_agreement: float = 0.999
    shrink_budget: int = 3000
    only: list[str] = field(default_factory=list)  # restrict to these targets


class Group(BaseModel):
    fn: str
    source: str
    kind: str
    sub: str
    count: int
    explained: bool = False
    reason: str = ""
    reproducer: dict[str, Any]
    examples: list[dict[str, Any]]


class FreshReport(BaseModel):
    spec: str
    seed: int
    reference: dict[str, Any]
    exact: bool
    sweep: str
    calls: int
    matched: int
    agreement: float
    wilson95: tuple[float, float]
    unsupported: int
    calls_by_fn: dict[str, int]
    sources: dict[str, int]
    skipped: dict[str, int]
    groups: list[Group]
    verdict: str
    reasons: list[str]
    seconds: float


def wilson(k: int, n: int, z: float = 1.959963984540054) -> tuple[float, float]:
    """The Wilson score interval for k successes in n trials (95% by default)."""
    if n == 0:
        return (0.0, 1.0)
    p = k / n
    den = 1 + z * z / n
    mid = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    # At k = 0 or k = n a bound is exactly 0 or 1; say so rather than round below it.
    return (0.0 if k == 0 else max(0.0, mid - half), 1.0 if k == n else min(1.0, mid + half))


def reference() -> dict[str, Any]:
    """What the reference Python is: its version, Unicode and limits."""
    return {"python": sys.version.split()[0], "implementation": sys.implementation.name,
            "unicode": unicodedata.unidata_version,
            "int_max_str_digits": sys.get_int_max_str_digits(),
            "recursion_limit": sys.getrecursionlimit()}


def load_spec(path: Path | str) -> Spec:
    """Import a spec file and read its `FUNCTIONS`."""
    path = Path(path).resolve()
    name = f"_pgchangeling_spec_{abs(hash(str(path)))}"
    loader = importlib.util.spec_from_file_location(name, path)
    if loader is None or loader.loader is None:
        raise ValueError(f"cannot import the spec {path}")
    module = importlib.util.module_from_spec(loader)
    sys.modules[name] = module
    loader.loader.exec_module(module)
    fns = getattr(module, "FUNCTIONS", None)
    if not isinstance(fns, list) or not all(isinstance(f, Fn) for f in fns):
        raise ValueError(f"{path}: FUNCTIONS must be a list of Fn")
    caller = getattr(module, "CALLER_FRAMES", 0)
    if not isinstance(caller, int) or isinstance(caller, bool) or not 0 <= caller <= 100:
        raise ValueError(f"{path}: CALLER_FRAMES must be an int from 0 to 100")
    return Spec(path=path, functions=fns, caller_frames=caller)


# --- the plan ---------------------------------------------------------------------------

@dataclass
class Item:
    source: str
    target: str
    args: list[Any]
    kwargs: dict[str, Any]
    cp: int | None = None  # the code point a sweep call carries


def sweep_points(sweep: str) -> list[int]:
    """The code points to sweep. `default`: planes 0 to 3 and plane 14, where every
    character any Unicode version has assigned so far lives (planes 4 to 13 have never had
    one; 15 and 16 are private use). `full`: every code point. `A-B`: hex bounds."""
    if sweep == "none":
        return []
    if sweep == "default":
        ranges = [(0, 0x3FFFF), (0xE0000, 0xE0FFF)]
    elif sweep == "full":
        ranges = [(0, 0x10FFFF)]
    else:
        lo, sep, hi = sweep.partition("-")
        if not sep:
            raise ValueError(f"--sweep: none, default, full or HEX-HEX, not {sweep!r}")
        ranges = [(int(lo, 16), min(int(hi, 16), 0x10FFFF))]
    return [cp for lo_, hi_ in ranges for cp in range(lo_, hi_ + 1)
            if not 0xD800 <= cp < 0xE000]


def _base(fn: Fn, rng: random.Random) -> Args:
    if fn.base is not None:
        return list(fn.base[0]), dict(fn.base[1])
    if fn.gen is not None:
        args, kwargs = fn.gen(rng)
        return list(args), dict(kwargs)
    return [default_value(p) for p in fn.params], {}


def _random_call(fn: Fn, rng: random.Random) -> Args:
    if fn.gen is not None:
        args, kwargs = fn.gen(rng)
        return list(args), dict(kwargs)
    args = [random_value(p, rng) for p in fn.params]
    kwargs = {k: random_value(d, rng) for k, d in fn.kwargs.items() if rng.random() < 0.5}
    return args, kwargs


def _probe_calls(fn: Fn, base: Args) -> Iterator[Item]:
    bargs, bkw = base
    if fn.shared_probes:
        for i, dom in enumerate(fn.params):
            for p in probes_for(dom) + wrong_types(dom):
                args = list(bargs)
                while len(args) <= i:
                    args.append(default_value(fn.params[len(args)]))
                args[i] = p.value
                yield Item(f"probe:{p.name}", fn.target, args, dict(bkw))
        for key, dom in fn.kwargs.items():
            for p in probes_for(dom) + wrong_types(dom):
                yield Item(f"probe:{p.name}", fn.target, list(bargs), {**bkw, key: p.value})
    if fn.probes is not None:
        for name, args, kwargs in fn.probes():
            yield Item(f"probe:{name}", fn.target, list(args), dict(kwargs))


def _text_params(fn: Fn) -> list[int]:
    return [i for i, d in enumerate(fn.params) if {"str", "numstr"} & set(domains(d))]


def sweep_calls(fn: Fn, base: Args, points: Sequence[int]) -> Iterator[Item]:
    """Each code point where the function reads text: `fn.sweep(ch)`, else each text
    parameter of `base` in turn (and each text keyword)."""
    bargs, bkw = base
    text_kw = [k for k, d in fn.kwargs.items() if {"str", "numstr"} & set(domains(d))]
    for cp in points:
        ch = chr(cp)
        if fn.sweep is not None:
            for args, kwargs in fn.sweep(ch):
                yield Item("sweep", fn.target, list(args), dict(kwargs), cp)
            continue
        for i in _text_params(fn):
            args = list(bargs)
            while len(args) <= i:
                args.append(default_value(fn.params[len(args)]))
            args[i] = ch
            yield Item("sweep", fn.target, args, dict(bkw), cp)
        for k in text_kw:
            yield Item("sweep", fn.target, list(bargs), {**bkw, k: ch}, cp)


def plan(spec: Spec, settings: FreshSettings, seed: int) -> Iterator[Item]:
    points = sweep_points(settings.sweep)
    for fn in spec.functions:
        if settings.only and fn.target not in settings.only:
            continue
        rng = random.Random(f"{seed}:{fn.target}")
        base = _base(fn, rng)
        for _ in range(settings.calls_per_fn):
            args, kwargs = _random_call(fn, rng)
            yield Item("random", fn.target, args, kwargs)
        yield from _probe_calls(fn, base)
        if points:
            yield from sweep_calls(fn, base, points)


# --- recording in the reference Python ---------------------------------------------------

def _record_one(rec: Recorder, fn: Callable[..., Any], target: str, args: list[Any],
                kwargs: dict[str, Any], extra: int = 0) -> Call | None:
    """One call as the `Recorder` keeps it, or None when it skips it. `rec` is active, so
    the target is the Recorder's own wrapper, installed where the original looks it up: the
    frames (a recursive target calls itself through the wrapper too), the argument and
    result rules and the error are the ones every tape was recorded with. The original gets
    the JSON round trip of the arguments, exactly what the port will get. Only the call
    itself runs with the recursion limit moved by `extra` (see `record`). `fn` is the
    target as `rec` installed it."""
    try:
        a = _plain(args, faithful=True)
        k = _plain(kwargs, faithful=True)
    except (TypeError, ValueError):
        return None
    before = len(rec.calls)
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(limit + extra)
    try:
        fn(*a, **k)
    except Exception:  # noqa: BLE001, S110  (the Recorder has kept the error)
        pass
    finally:
        sys.setrecursionlimit(limit)
    if len(rec.calls) == before:
        return None
    call = rec.calls.pop()
    # The arguments as they were before the call (the original may change its own).
    return call.model_copy(update={"args": _plain(args), "kwargs": _plain(kwargs)})


def _frames() -> int:
    """Python frames on this thread's stack, the caller's included."""
    n = 0
    frame: types.FrameType | None = sys._getframe(1)
    while frame is not None:
        n, frame = n + 1, frame.f_back
    return n


def record(items: Sequence[tuple[str, list[Any], dict[str, Any]]], *,
           caller_frames: int = 0) -> list[Call | None]:
    """Record `items` on the original as the `Recorder` records a target called from a
    script's top level, or `caller_frames` frames below it (1: from the script's `main()`).

    Near the recursion limit the original's answer depends on how deep the caller's stack
    already is: one frame more can turn a result into RecursionError, and the port follows
    the depth its tapes were recorded at. So each call goes through the Recorder's wrapper,
    in a new thread (with a 256 MiB stack, so deep recursion meets Python's limit before the
    end of the thread's stack), and the recursion limit is moved by exactly the frames this
    harness puts under the wrapper beyond the ones a recording script has there. The answer
    is then the same wherever this function is called from."""
    out: list[Call | None] = []
    box: list[BaseException] = []

    def work() -> None:
        # Frames under the wrapper: the thread's own, this one's and _record_one's (the
        # count below, plus one). A recording script has its module's frame there, plus
        # `caller_frames`.
        extra = _frames() + 1 - (1 + caller_frames)
        try:
            names = sorted({target for target, _, _ in items})
            with Recorder(names) as rec:
                fns = {name: _resolve(name)[2] for name in names}
                for target, args, kwargs in items:
                    out.append(_record_one(rec, fns[target], target, args, kwargs, extra))
        except BaseException as exc:  # noqa: BLE001  (re-raised in the caller)
            box.append(exc)

    old = threading.stack_size()
    threading.stack_size(256 * 1024 * 1024)
    try:
        t = threading.Thread(target=work, daemon=True)
        t.start()
    finally:
        threading.stack_size(old)
    t.join()
    if box:
        raise box[0]
    # A call is kept only if the replay can send it from here: JSON nested deeper than
    # this thread's recursion limit allows would fail in the replay, not in the port.
    for i, c in enumerate(out):
        if c is not None:
            try:
                json.dumps([c.args, c.kwargs, c.result])
            except (ValueError, RecursionError):
                out[i] = None
    return out


# --- the original against itself: other hash seeds and memory layouts -------------------

def _rerecord_main() -> None:
    """Worker: `python -c '...' SPEC PAD SYSPATH_JSON`, calls as JSON lines on stdin, the
    recorded calls (or null) as JSON lines on stdout."""
    spec_path, pad, path_json = sys.argv[1], int(sys.argv[2]), sys.argv[3]
    for p in reversed(json.loads(path_json)):
        if p not in sys.path:
            sys.path.insert(0, p)
    spec = load_spec(spec_path)
    ballast = [object() for _ in range(pad)] + [bytearray(pad % 4093 + 1)]
    items = [(r["fn"], r["args"], r["kwargs"])
             for r in (json.loads(line) for line in sys.stdin if line.strip())]
    calls = record(items, caller_frames=spec.caller_frames)
    for c in calls:
        sys.stdout.write((c.model_dump_json() if c else "null") + "\n")
    del ballast


def rerecord(spec: Spec, calls: Sequence[Call], runs: int) -> list[list[Call | None]]:
    """`calls` recorded again on the original in `runs` fresh processes, each with its own
    hash seed and memory layout. Returns, per call, what each run recorded."""
    out: list[list[Call | None]] = [[] for _ in calls]
    text = "".join(json.dumps({"fn": c.fn, "args": c.args, "kwargs": c.kwargs}) + "\n"
                   for c in calls)
    for i in range(runs):
        env = dict(os.environ, PYTHONHASHSEED=str(1000 + 7919 * i))
        code = "from pgchangeling.fresh import _rerecord_main; _rerecord_main()"
        proc = subprocess.run(
            [sys.executable, "-c", code, str(spec.path), str(997 * i + 13),
             json.dumps([p for p in sys.path if p])],
            input=text, capture_output=True, text=True, env=env, timeout=600, check=False)
        lines = proc.stdout.split("\n")
        for j in range(len(calls)):
            line = lines[j] if j < len(lines) else "null"
            out[j].append(Call.model_validate_json(line) if line not in ("", "null") else None)
    return out


# --- shrinking ----------------------------------------------------------------------------

def _size(args: Any) -> int:
    return len(json.dumps(args, ensure_ascii=False))


def _smaller(value: Any, depth: int = 0) -> Iterator[Any]:
    """Simpler variants of `value`, roughly smallest first."""
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, int):
        for v in (0, 1, -1, value // 2, int(value / 10) if abs(value) < 2 ** 53 else value // 10,
                  abs(value)):
            if v != value:
                yield v
        return
    if isinstance(value, float):
        for f in (0.0, 1.0, float(round(value)) if math.isfinite(value) else 0.0):
            if repr(f) != repr(value):
                yield f
        return
    if isinstance(value, str):
        yield from _cut(value)
        return
    if isinstance(value, list):
        yield from _cut(value)
        if depth < 3:
            for i, x in enumerate(value[:8]):
                for y in _smaller(x, depth + 1):
                    yield value[:i] + [y] + value[i + 1:]
        return
    if isinstance(value, dict):
        keys = list(value)
        if keys:
            yield {}
        for k in keys[:32]:
            yield {kk: vv for kk, vv in value.items() if kk != k}
        if depth < 3:
            for k in keys[:8]:
                for y in _smaller(value[k], depth + 1):
                    yield {**value, k: y}


def _cut(seq: Any) -> Iterator[Any]:
    """ddmin-style: remove chunks of halving size, at most 24 positions per size."""
    n = len(seq)
    if n == 0:
        return
    yield seq[:0]
    size = n // 2 or 1
    while size >= 1:
        starts = list(range(0, n, size))
        for s in starts[:24]:
            yield seq[:s] + seq[s + size:]
        if size == 1:
            break
        size //= 2


def _candidates(args: list[Any], kwargs: dict[str, Any]) -> list[Args]:
    out: list[Args] = []
    for i, a in enumerate(args):
        for v in _smaller(a):
            out.append((args[:i] + [v] + args[i + 1:], kwargs))
    for k, a in kwargs.items():
        for v in _smaller(a):
            out.append((args, {**kwargs, k: v}))
    for k in kwargs:
        out.append((args, {kk: vv for kk, vv in kwargs.items() if kk != k}))
    limit = _size([args, kwargs])
    seen: set[str] = set()
    keep: list[tuple[int, Args]] = []
    for cand_args, cand_kwargs in out:
        try:
            key = json.dumps([cand_args, cand_kwargs], ensure_ascii=False)
        except (TypeError, ValueError, RecursionError):
            continue
        if len(key) < limit and key not in seen:
            seen.add(key)
            keep.append((len(key), (cand_args, cand_kwargs)))
    keep.sort(key=lambda x: x[0])
    return [c for _, c in keep]


def _signature(r: Result) -> tuple[str, str]:
    return (r.kind, f"{r.call.error or 'result'} -> {r.got_error or 'result'}"
            if r.kind == "error" else "")


def shrink(first: Result, adapter: Adapter, settings: FreshSettings, *,
           caller_frames: int = 0) -> Result:
    """The smallest input found that still disagrees the same way as `first`."""
    best = first
    budget = settings.shrink_budget
    want = _signature(first)
    while budget > 0:
        cands = _candidates(best.call.args, best.call.kwargs)[:min(400, budget)]
        if not cands:
            break
        budget -= len(cands)
        recorded = [c for c in record([(best.call.fn, a, k) for a, k in cands],
                                      caller_frames=caller_frames) if c]
        if not recorded:
            break
        results = replay(recorded, adapter, exact=settings.exact, window=settings.window)
        better = next((r for r in results if not r.ok and _signature(r) == want), None)
        if better is None:
            break
        best = better
    return best


# --- running the stage ---------------------------------------------------------------------

def _answer(r: Result) -> dict[str, Any]:
    if r.kind == "unsupported":
        return {"unsupported": True}
    if r.got_error is not None:
        return {"error": r.got_error}
    if r.kind == "crash" or r.kind == "protocol":
        return {"crash": r.detail}
    return {"result": r.got}


def _original(c: Call) -> dict[str, Any]:
    return {"error": c.error} if c.error is not None else {"result": c.result}


def _key(source: str, r: Result) -> tuple[str, str, str, str]:
    sub = (f"{r.call.error or 'result'} -> {r.got_error or 'result'}" if r.kind == "error"
           else r.detail.partition(" at ")[2] if r.kind == "value" else "")
    return (r.call.fn, source, r.kind, sub)


def _cp_note(cp: int | None) -> dict[str, Any]:
    if cp is None:
        return {}
    ch = chr(cp)
    return {"code_point": f"U+{cp:04X}", "category_in_reference": unicodedata.category(ch),
            "name_in_reference": unicodedata.name(ch, "")}


def _explain(group: Group, explanations: Sequence[dict[str, Any]]) -> str:
    for e in explanations:
        reason = str(e.get("reason", "")).strip()
        if not reason or e.get("fn") != group.fn:
            continue
        if all(e.get(k) in (None, getattr(group, k)) for k in ("source", "kind", "sub")):
            return reason
    return ""


def _varies(spec: Spec, sample: Sequence[Result], runs: int, exact: bool) -> str:
    """A reason when the original disagrees with itself on every sampled call and the port
    gives one of the original's answers each time; else ""."""
    again = rerecord(spec, [r.call for r in sample], runs)
    for r, others in zip(sample, again, strict=True):
        answers = {json.dumps(_original(c), sort_keys=True) for c in [r.call, *others] if c}
        if len(answers) < 2:
            return ""
        got = _answer(r)
        if not any(_judge(c, got, exact=exact).ok for c in others if c):
            return ""
    return (f"the original varies across hash seeds and memory layouts ({runs} more runs); "
            "the port gives one of its answers")


def run_fresh(spec: Spec, adapter: Adapter, settings: FreshSettings, *,
              explanations: Sequence[dict[str, Any]] = (),
              progress: Callable[[str], None] | None = None) -> FreshReport:
    started = time.monotonic()
    seed = settings.seed if settings.seed is not None else random.SystemRandom().getrandbits(48)
    calls = matched = unsupported = 0
    by_fn: dict[str, int] = {f.target: 0 for f in spec.functions
                             if not settings.only or f.target in settings.only}
    sources: dict[str, int] = {}
    skipped: dict[str, int] = {}
    failures: dict[tuple[str, str, str, str], list[tuple[Result, int | None]]] = {}
    counts: dict[tuple[str, str, str, str], int] = {}

    def flush(batch: list[Item]) -> None:
        nonlocal calls, matched, unsupported
        recorded = record([(it.target, it.args, it.kwargs) for it in batch],
                          caller_frames=spec.caller_frames)
        kept = [(it, c) for it, c in zip(batch, recorded, strict=True) if c is not None]
        for it, c in zip(batch, recorded, strict=True):
            if c is None:
                skipped[it.source] = skipped.get(it.source, 0) + 1
        results = replay([c for _, c in kept], adapter, exact=settings.exact,
                         window=settings.window)
        for (it, _), r in zip(kept, results, strict=True):
            calls += 1
            by_fn[it.target] = by_fn.get(it.target, 0) + 1
            sources[it.source] = sources.get(it.source, 0) + 1
            if r.ok:
                matched += 1
                continue
            unsupported += r.kind == "unsupported"
            key = _key(it.source, r)
            counts[key] = counts.get(key, 0) + 1
            kept_list = failures.setdefault(key, [])
            if len(kept_list) < 50:
                kept_list.append((r, it.cp))
        if progress:
            progress(f"{calls:,} calls, {calls - matched:,} disagree")

    batch: list[Item] = []
    for item in plan(spec, settings, seed):
        batch.append(item)
        if len(batch) >= settings.chunk:
            flush(batch)
            batch = []
    if batch:
        flush(batch)

    groups: list[Group] = []
    for key, items in sorted(failures.items(), key=lambda kv: -counts[kv[0]]):
        fn, source, kind, sub = key
        first, cp = min(items, key=lambda x: _size([x[0].call.args, x[0].call.kwargs]))
        small = (shrink(first, adapter, settings, caller_frames=spec.caller_frames)
                 if kind != "crash" else first)
        reproducer = {"fn": fn, "args": small.call.args, "kwargs": small.call.kwargs,
                      "original": _original(small.call), "port": _answer(small),
                      **_cp_note(cp)}
        examples = [{"args": r.call.args, "kwargs": r.call.kwargs, "original": _original(r.call),
                     "port": _answer(r), **_cp_note(c)} for r, c in items[:3]]
        g = Group(fn=fn, source=source, kind=kind, sub=sub, count=counts[key],
                  reproducer=reproducer, examples=examples)
        reason = _explain(g, explanations)
        if not reason and settings.layouts > 0 and kind in ("value", "error"):
            reason = _varies(spec, [small, *(r for r, _ in items[:2] if r is not first)],
                             settings.layouts, settings.exact)
        g.explained, g.reason = bool(reason), reason
        groups.append(g)

    agreement = matched / calls if calls else 0.0
    reasons: list[str] = []
    open_groups = [g for g in groups if not g.explained]
    if open_groups:
        n = sum(g.count for g in open_groups)
        reasons.append(f"{len(open_groups)} disagreement group(s) not explained "
                       f"({n:,} call(s))")
    if calls < settings.min_calls:
        reasons.append(f"only {calls:,} calls, below the minimum of {settings.min_calls:,}")
    if agreement < settings.min_agreement:
        reasons.append(f"agreement {agreement:.4%} is below {settings.min_agreement:.4%}")
    for fn_name, n in by_fn.items():
        if n == 0:
            reasons.append(f"no call to {fn_name} could be recorded")
    return FreshReport(
        spec=spec.path.name, seed=seed,
        reference={**reference(), "caller_frames": spec.caller_frames}, exact=settings.exact,
        sweep=settings.sweep, calls=calls, matched=matched, agreement=agreement,
        wilson95=wilson(matched, calls), unsupported=unsupported, calls_by_fn=by_fn,
        sources=dict(sorted(sources.items())), skipped=dict(sorted(skipped.items())),
        groups=groups, verdict="fail" if reasons else "pass", reasons=reasons,
        seconds=round(time.monotonic() - started, 1))


def _short(value: Any, width: int = 90) -> str:
    text = json.dumps(value, ensure_ascii=True)
    return text if len(text) <= width else f"{text[:width - 20]}...({len(text):,} chars)"


def summary(report: FreshReport, show: int = 10) -> list[str]:
    ref = report.reference
    lo, hi = report.wilson95
    out = [f"fresh: {report.calls:,} calls on {len(report.calls_by_fn)} function(s), seed "
           f"{report.seed}, Python {ref['python']} (Unicode {ref['unicode']})"
           + (", exact" if report.exact else ""),
           f"agreement {report.matched:,} of {report.calls:,} ({report.agreement:.4%}), "
           f"Wilson 95% [{lo:.4%}, {hi:.4%}]"]
    if report.groups:
        n_open = sum(not g.explained for g in report.groups)
        out.append(f"{len(report.groups)} disagreement group(s), {n_open} not explained:")
        for g in report.groups[:show]:
            rep = g.reproducer
            where = f" {rep['code_point']}" if "code_point" in rep else ""
            out.append(f"  {g.fn} {g.source}{where} {g.kind}"
                       + (f" ({g.sub})" if g.sub else "") + f", {g.count:,} call(s)"
                       + (f" [explained: {g.reason}]" if g.explained else ""))
            out.append(f"    args {_short(rep['args'])} kwargs {_short(rep['kwargs'], 40)}")
            out.append(f"    original {_short(rep['original'], 60)}  port "
                       f"{_short(rep['port'], 60)}")
        if len(report.groups) > show:
            out.append(f"  and {len(report.groups) - show} more group(s)")
    out.append(f"verdict: {report.verdict}" + (f" ({'; '.join(report.reasons)})"
                                                if report.reasons else ""))
    return out
