"""Black-box case generators: deterministic cases from ``qa/spec.toml``.

Each generator returns :class:`~pgchangeling.qa.oracle.Case` objects; :func:`run` records
them on the original (the tape is ``shadow/qa/<id>.jsonl``), replays the tape on the port
and returns the :class:`~pgchangeling.qa.model.TechniqueResult`. Every generator is
deterministic: the same spec and seed give the same cases in the same order.

* ``ep``: one case per value of every equivalence class of every param, the others nominal.
* ``bva``: each boundary value of each param (declared, and each side of min, max and the
  length limits), the others nominal.
* ``decision``: one case per decision-table rule, with the outcome class the rule expects
  checked on the original as well.
* ``state``: every transition of every state machine, each reached by the shortest walk from
  the initial state, run from a fresh state.
* ``usecase``: each declared call sequence, run from a fresh state.
* ``errorguess``: the spec's guesses plus built-in ones (None, empty, huge, missing and
  extra arguments, values at the edges of 64-bit integers and doubles).
* ``pairwise``: an IPOG covering array over one representative per class of each param;
  :func:`covers` checks it covers every pair.
* ``oat``: a standard orthogonal array (L4, L8, L9, L16, L18, L27) when the params fit one.
* ``fuzz``: seeded, structure-aware values from the spec plus raw malformed input; each
  mismatch is shrunk to a smaller case that still mismatches.
"""

from __future__ import annotations

import itertools
import json
import random
from collections import deque
from collections.abc import Callable, Sequence
from typing import Any

from pgchangeling import Call, Result
from pgchangeling.qa.model import FAMILY_OF, Metric, QAContext, TechniqueResult
from pgchangeling.qa.oracle import Case, Recording, compare, finish, record
from pgchangeling.qa.spec import (
    Function,
    Machine,
    Param,
    Spec,
    Transition,
    boundaries,
    build_call,
    classes_of,
    representatives,
)

BAR = ("every generated case runs on the original, meets any outcome the spec states, and "
       "the port gives the same answer")


class SpecError(ValueError):
    """The spec contradicts itself (a rule names a class that does not exist...)."""


def _case(fn: Function, values: dict[str, Any], label: str, expect: str = "") -> Case:
    args, kwargs = build_call(fn, values)
    return Case(fn=fn.target, args=args, kwargs=kwargs, label=label, expect=expect)


# --- ep, bva, decision ---------------------------------------------------------------------

def gen_ep(spec: Spec) -> list[Case]:
    out: list[Case] = []
    for fn in spec.functions:
        out.append(_case(fn, {}, "all nominal"))
        for p in fn.params:
            for cls in classes_of(p):
                for i, v in enumerate(cls.values):
                    kind = "valid" if cls.valid else "invalid"
                    out.append(_case(fn, {p.name: v}, f"{p.name} in {kind} class "
                                                      f"{cls.name!r} #{i}"))
    return out


def gen_bva(spec: Spec) -> list[Case]:
    out: list[Case] = []
    for fn in spec.functions:
        for p in fn.params:
            for v in boundaries(p):
                out.append(_case(fn, {p.name: v}, f"{p.name} at {json.dumps(v)[:40]}"))
    return out


def gen_decision(spec: Spec) -> list[Case]:
    out: list[Case] = []
    for fn in spec.functions:
        by_name = {p.name: p for p in fn.params}
        for rule in fn.rules:
            values: dict[str, Any] = {}
            for pname, cname in rule.when.items():
                p = by_name.get(pname)
                if p is None:
                    raise SpecError(f"{fn.target} rule {rule.name!r}: no param {pname!r}")
                cls = next((c for c in classes_of(p) if c.name == cname), None)
                if cls is None or not cls.values:
                    raise SpecError(f"{fn.target} rule {rule.name!r}: param {pname!r} has "
                                    f"no class {cname!r} with values")
                values[pname] = cls.values[0]
            out.append(_case(fn, values, f"rule {rule.name!r}", rule.expect))
    return out


# --- state, usecase -------------------------------------------------------------------------

def shortest_walk(m: Machine, goal: str) -> list[Transition] | None:
    """The shortest list of transitions from the initial state to ``goal``."""
    prev: dict[str, tuple[str, Transition] | None] = {m.initial: None}
    queue = deque([m.initial])
    while queue:
        s = queue.popleft()
        if s == goal:
            walk: list[Transition] = []
            while prev[s] is not None:
                s0, t = prev[s]  # type: ignore[misc]
                walk.append(t)
                s = s0
            return walk[::-1]
        for t in m.transitions:
            if t.source == s and t.to not in prev:
                prev[t.to] = (s, t)
                queue.append(t.to)
    return None


def gen_state(spec: Spec) -> tuple[list[Case], list[str], Metric]:
    out: list[Case] = []
    notes: list[str] = []
    seq = 0
    total = covered = 0
    for m in spec.machines:
        for t in m.transitions:
            total += 1
            walk = shortest_walk(m, t.source)
            if walk is None:
                notes.append(f"{m.name}: state {t.source!r} cannot be reached from "
                             f"{m.initial!r}, so {t.event!r} is not tested")
                continue
            covered += 1
            label = f"{m.name}: {t.source} -{t.event}-> {t.to}"
            steps = ([m.reset] if m.reset else []) + [w.call for w in walk] + [t.call]
            for i, s in enumerate(steps):
                out.append(Case(fn=s.fn, args=s.args, kwargs=s.kwargs, seq=seq,
                                label=f"{label} step {i}", expect=s.expect))
            seq += 1
    return out, notes, Metric(name="transitions exercised", hit=covered, total=total)


def gen_usecase(spec: Spec) -> list[Case]:
    out: list[Case] = []
    for seq, uc in enumerate(spec.usecases):
        for i, s in enumerate(uc.steps):
            out.append(Case(fn=s.fn, args=s.args, kwargs=s.kwargs, seq=seq,
                            label=f"use case {uc.name!r} step {i}", expect=s.expect))
    return out


# --- error guessing -------------------------------------------------------------------------

def _guesses_for(p: Param) -> list[Any]:
    g: list[Any] = []
    if p.type not in ("none", "any"):
        g.append(None)
    if p.type == "str":
        g += ["", " ", "\x00", "a" * 10_000, "﻿x", "x\r\n"]
    elif p.type == "int":
        g += [-1, 0, 2**63 - 1, 2**63, -(2**63) - 1, 2**64]
    elif p.type == "float":
        g += [-0.0, 1e308, 5e-324, 0.1 + 0.2, 2.5]
    elif p.type == "list":
        g += [[], [None], [[]]]
    elif p.type == "dict":
        g += [{}, {"": None}]
    elif p.type == "bool":
        g += [0, 1]
    return g


def gen_errorguess(spec: Spec) -> list[Case]:
    out: list[Case] = []
    for fn in spec.functions:
        for eg in fn.errorguesses:
            out.append(Case(fn=fn.target, args=eg.args, kwargs=eg.kwargs,
                            label=f"guess: {eg.why or 'from the spec'}"))
        for p in fn.params:
            for v in _guesses_for(p):
                out.append(_case(fn, {p.name: v}, f"guess {p.name}={json.dumps(v)[:30]}"))
        args, kwargs = build_call(fn, {})
        if args:
            out.append(Case(fn=fn.target, args=args[:-1], kwargs=kwargs,
                            label="guess: one argument short"))
        out.append(Case(fn=fn.target, args=[*args, None], kwargs=kwargs,
                        label="guess: one argument too many"))
        out.append(Case(fn=fn.target, args=args, kwargs={**kwargs, "__bogus__": 1},
                        label="guess: an unknown keyword"))
    return out


# --- pairwise: IPOG ------------------------------------------------------------------------

def ipog(levels: Sequence[int]) -> list[list[int]]:
    """A 2-way covering array for factors with ``levels[i]`` values each (IPOG: grow each
    row by the value covering most new pairs, then add rows for the pairs still missing)."""
    n = len(levels)
    if n == 0 or any(v <= 0 for v in levels):
        return []
    if n == 1:
        return [[v] for v in range(levels[0])]
    rows: list[list[int | None]] = [[a, b] for a in range(levels[0]) for b in range(levels[1])]
    for i in range(2, n):
        missing = {(j, vj, vi) for j in range(i) for vj in range(levels[j])
                   for vi in range(levels[i])}
        for r in rows:
            best, gain = 0, -1
            for vi in range(levels[i]):
                g = sum(1 for j in range(i) if (j, r[j], vi) in missing)
                if g > gain:
                    best, gain = vi, g
            r.append(best)
            for j in range(i):
                missing.discard((j, r[j], best))
        extra: list[list[int | None]] = []
        for j, vj, vi in sorted(missing):
            for r in extra:
                if r[i] == vi and r[j] is None:
                    r[j] = vj
                    break
            else:
                row: list[int | None] = [None] * (i + 1)
                row[j], row[i] = vj, vi
                extra.append(row)
        rows += extra
    return [[0 if v is None else v for v in r] for r in rows]


def covers(rows: Sequence[Sequence[int]], levels: Sequence[int], strength: int = 2) -> bool:
    """True when every combination of values of every ``strength`` factors appears."""
    for cols in itertools.combinations(range(len(levels)), strength):
        seen = {tuple(r[c] for c in cols) for r in rows}
        need = set(itertools.product(*(range(levels[c]) for c in cols)))
        if not need <= seen:
            return False
    return True


def pairs_covered(rows: Sequence[Sequence[int]], levels: Sequence[int]) -> tuple[int, int]:
    """(value pairs the rows cover, value pairs there are), over every two factors."""
    hit = total = 0
    for a, b in itertools.combinations(range(len(levels)), 2):
        total += levels[a] * levels[b]
        hit += len({(r[a], r[b]) for r in rows})
    return hit, total


def gen_pairwise(spec: Spec) -> tuple[list[Case], Metric]:
    """Cases from an IPOG array per function; the metric counts the value pairs the rows
    actually cover, measured on the rows, not assumed."""
    out: list[Case] = []
    hit = total = 0
    for fn in spec.functions:
        reps = [representatives(p) for p in fn.params]
        levels = [len(r) for r in reps]
        rows = ipog(levels)
        h, t = pairs_covered(rows, levels)
        hit, total = hit + h, total + t
        for k, row in enumerate(rows):
            values = {p.name: reps[i][row[i]] for i, p in enumerate(fn.params)}
            out.append(_case(fn, values, f"pairwise row {k}"))
    return out, Metric(name="value pairs covered by the rows", hit=hit, total=total)


# --- orthogonal arrays ---------------------------------------------------------------------

def _two_level(k: int) -> list[list[int]]:
    """L(2^k) with 2^k - 1 two-level columns: column ``m`` of run ``r`` is the parity of
    ``r & m``."""
    return [[bin(r & m).count("1") % 2 for m in range(1, 2**k)] for r in range(2**k)]


def _three_level(k: int) -> list[list[int]]:
    """L(3^k) with (3^k - 1) / 2 three-level columns: one per vector over GF(3) whose first
    non-zero entry is 1."""
    vecs = [v for v in itertools.product(range(3), repeat=k)
            if any(v) and next(x for x in v if x) == 1]
    vecs.sort(key=lambda v: [x == 0 for x in v][::-1] + list(v))
    runs = list(itertools.product(range(3), repeat=k))
    return [[sum(a * b for a, b in zip(r, v, strict=True)) % 3 for v in vecs] for r in runs]


# Taguchi L18: one two-level column, then seven three-level columns (levels from 0).
_L18 = [[int(c) - 1 for c in row] for row in (
    "11111111", "11222222", "11333333", "12112233", "12223311", "12331122",
    "13121323", "13232131", "13313212", "21133221", "21211332", "21322113",
    "22123132", "22231213", "22312321", "23132312", "23213123", "23321231")]

# name -> (rows, levels per column)
ARRAYS: dict[str, tuple[list[list[int]], list[int]]] = {
    "L4": (_two_level(2), [2] * 3),
    "L8": (_two_level(3), [2] * 7),
    "L9": (_three_level(2), [3] * 4),
    "L16": (_two_level(4), [2] * 15),
    "L18": (_L18, [2] + [3] * 7),
    "L27": (_three_level(3), [3] * 13),
}


def is_orthogonal(rows: Sequence[Sequence[int]], levels: Sequence[int]) -> bool:
    """Strength 2: every pair of columns shows each level pair equally often."""
    for a, b in itertools.combinations(range(len(levels)), 2):
        counts: dict[tuple[int, int], int] = {}
        for r in rows:
            counts[(r[a], r[b])] = counts.get((r[a], r[b]), 0) + 1
        if len(counts) != levels[a] * levels[b] or len(set(counts.values())) != 1:
            return False
    return True


def choose_array(levels: Sequence[int]) -> tuple[str, list[int]] | None:
    """The smallest standard array that holds factors with these level counts (each at
    most 3), and the column given to each factor; None when none fits. A two-level factor
    may take a three-level column, its third level mapped back onto its first (the usual
    dummy-level assignment)."""
    if len(levels) < 2 or any(v > 3 or v < 1 for v in levels):
        return None
    for name in sorted(ARRAYS, key=lambda n: len(ARRAYS[n][0])):
        _, col_levels = ARRAYS[name]
        free = list(range(len(col_levels)))
        assign: list[int] = [-1] * len(levels)
        for f in sorted(range(len(levels)), key=lambda f: -levels[f]):
            fit = [c for c in free if col_levels[c] >= levels[f]]
            if not fit:
                break
            c = min(fit, key=lambda c: col_levels[c])
            assign[f] = c
            free.remove(c)
        else:
            return name, assign
    return None


def gen_oat(spec: Spec) -> tuple[list[Case], list[str]]:
    out: list[Case] = []
    notes: list[str] = []
    for fn in spec.functions:
        reps = [representatives(p)[:3] for p in fn.params]
        levels = [len(r) for r in reps]
        pick = choose_array(levels)
        if pick is None:
            notes.append(f"{fn.target}: no standard array fits {len(levels)} factor(s) with "
                         f"levels {levels} (needs 2 to 15 factors of at most 3 levels)")
            continue
        name, assign = pick
        rows, _ = ARRAYS[name]
        notes.append(f"{fn.target}: {name}, {len(rows)} runs for levels {levels}")
        for k, row in enumerate(rows):
            values = {p.name: reps[i][row[assign[i]] % levels[i]]
                      for i, p in enumerate(fn.params)}
            out.append(_case(fn, values, f"{name} run {k}"))
    return out, notes


# --- fuzz ----------------------------------------------------------------------------------

_ALPHABET = ("abcXYZ019 -_.,;:/\\'\"\t\n" "éßİı̀​ "
             " ٠Ａ\U0001d11e")
_JUNK: list[Any] = [None, [], {}, True, 1.5, "x", [[]], {"a": [1]}, -1, ""]


def _rand_str(rng: random.Random, lo: int = 0, hi: int = 24) -> str:
    return "".join(rng.choice(_ALPHABET) for _ in range(rng.randint(lo, hi)))


def _mutate_str(s: str, rng: random.Random) -> str:
    if not s:
        return _rand_str(rng, 1, 4)
    i = rng.randrange(len(s))
    op = rng.randrange(4)
    if op == 0:
        return s[:i] + rng.choice(_ALPHABET) + s[i:]
    if op == 1:
        return s[:i] + s[i + 1:]
    if op == 2:
        return s[:i] + rng.choice(_ALPHABET) + s[i + 1:]
    return s + s


def fuzz_value(p: Param, rng: random.Random) -> Any:
    """A value for ``p``: a class value, a boundary, a mutation of one, or a fresh one."""
    pick = rng.randrange(4)
    pool = [v for c in classes_of(p) for v in c.values]
    if pick == 0 and pool:
        return rng.choice(pool)
    if pick == 1:
        b = boundaries(p)
        if b:
            return rng.choice(b)
    if p.type == "str":
        base = rng.choice([v for v in pool if isinstance(v, str)] or [""])
        return _mutate_str(base, rng) if pick == 2 else _rand_str(rng)
    if p.type == "int":
        lo = int(p.min) if p.min is not None else -(2**31)
        hi = int(p.max) if p.max is not None else 2**31
        return rng.choice([rng.randint(lo, hi), rng.randint(-(2**70), 2**70), 0, -1])
    if p.type == "float":
        flo = p.min if p.min is not None else -1e9
        fhi = p.max if p.max is not None else 1e9
        return rng.choice([rng.uniform(flo, fhi), 0.0, -0.0, 1e308, 5e-324,
                           round(rng.uniform(-10, 10), 1)])
    if p.type == "bool":
        return rng.random() < 0.5
    if p.type == "list":
        return [rng.randint(-5, 5) for _ in range(rng.randint(0, 6))]
    if p.type == "dict":
        return {_rand_str(rng, 1, 4): rng.randint(0, 9) for _ in range(rng.randint(0, 3))}
    return rng.choice(pool or _JUNK)


def gen_fuzz(spec: Spec, seed: int, n: int) -> list[Case]:
    """``n`` cases per function: four in five structure-aware, one in five malformed."""
    rng = random.Random(seed)
    out: list[Case] = []
    for fn in spec.functions:
        for k in range(n):
            values = {p.name: fuzz_value(p, rng) for p in fn.params}
            args, kwargs = build_call(fn, values)
            label = f"fuzz {k}"
            if rng.random() < 0.2:
                kind = rng.randrange(3)
                if kind == 0 and args:
                    args[rng.randrange(len(args))] = rng.choice(_JUNK)
                    label += " malformed: wrong type"
                elif kind == 1 and args:
                    args = args[:-1]
                    label += " malformed: missing argument"
                else:
                    args = [*args, rng.choice(_JUNK)]
                    label += " malformed: extra argument"
            out.append(Case(fn=fn.target, args=args, kwargs=kwargs, label=label))
    return out


def _simpler(v: Any) -> list[Any]:
    if isinstance(v, bool) or v is None:
        return []
    if isinstance(v, str):
        if not v:
            return []
        h = len(v) // 2
        out = ["", v[:h], v[h:]]
        if len(v) <= 16:
            out += [v[:i] + v[i + 1:] for i in range(len(v))]
        return [x for x in out if len(x) < len(v)]
    if isinstance(v, int):
        return [x for x in (0, v // 2, -v if v < 0 else None) if x is not None and x != v
                and abs(x) < abs(v)]
    if isinstance(v, float):
        return [x for x in (0.0, float(int(v)), round(v, 1)) if x != v
                and abs(x) <= abs(v)]
    if isinstance(v, list):
        h = len(v) // 2
        return [x for x in ([], v[:h], v[h:]) if len(x) < len(v)]
    if isinstance(v, dict):
        return [{}] if v else []
    return []


def shrink_candidates(case: Case) -> list[Case]:
    out: list[Case] = []
    for i, a in enumerate(case.args):
        for s in _simpler(a):
            out.append(Case(fn=case.fn, args=[*case.args[:i], s, *case.args[i + 1:]],
                            kwargs=case.kwargs, label=case.label + " shrunk"))
    for k, v in case.kwargs.items():
        for s in _simpler(v):
            out.append(Case(fn=case.fn, args=case.args, kwargs={**case.kwargs, k: s},
                            label=case.label + " shrunk"))
    return out


def shrink(case: Case, still_fails: Callable[[list[Case]], int | None],
           rounds: int = 60) -> Case:
    """Greedily replace ``case`` with the first simpler candidate that still fails.

    ``still_fails`` gets a batch of candidates and answers the index of the first one that
    still mismatches, or None.
    """
    for _ in range(rounds):
        cands = shrink_candidates(case)
        if not cands:
            break
        i = still_fails(cands)
        if i is None:
            break
        case = cands[i]
    return case


def _mismatch_oracle(spec: Spec, ctx: QAContext) -> Callable[[list[Case]], int | None]:
    def still_fails(cands: list[Case]) -> int | None:
        rec = record(spec, cands, time_limit_s=ctx.time_limit_s * 10)
        res = compare(rec.calls, ctx) or []
        for r, c in zip(res, rec.cases, strict=True):
            if not r.ok:
                return next(i for i, x in enumerate(cands) if x is c)
        return None
    return still_fails


# --- run ----------------------------------------------------------------------------------

def _no_cases(tid: str, spec: Spec, what: str) -> TechniqueResult:
    why = spec.not_applicable.get(tid, "")
    if why:
        return TechniqueResult.not_applicable(tid, why, side="both")
    return TechniqueResult(id=tid, family="black", bar=BAR, ok=False,
                           notes=f"the spec declares no {what}; declare some, or give the "
                                 f"reason under [not_applicable] {tid} = \"...\"")


def run(tid: str, spec: Spec, ctx: QAContext) -> TechniqueResult:
    """Generate, record on the original, replay on the port, and judge one technique."""
    notes: list[str] = []
    metric: Metric | None = None
    try:
        if tid == "ep":
            cases = gen_ep(spec)
        elif tid == "bva":
            cases = gen_bva(spec)
        elif tid == "decision":
            cases = gen_decision(spec)
            if not cases:
                return _no_cases(tid, spec, "decision rules")
        elif tid == "state":
            if not spec.machines:
                return _no_cases(tid, spec, "state machines")
            cases, notes, metric = gen_state(spec)
        elif tid == "usecase":
            cases = gen_usecase(spec)
            if not cases:
                return _no_cases(tid, spec, "use cases")
        elif tid == "errorguess":
            cases = gen_errorguess(spec)
        elif tid == "pairwise":
            cases, metric = gen_pairwise(spec)
        elif tid == "oat":
            cases, notes = gen_oat(spec)
            if not cases:
                return TechniqueResult.not_applicable(
                    tid, spec.not_applicable.get(tid) or "No ported function has between 2 "
                    "and 15 parameters of at most 3 levels, so no standard orthogonal array "
                    "fits: " + "; ".join(notes) + ".")
        elif tid == "fuzz":
            cases = gen_fuzz(spec, ctx.seed, ctx.fuzz_cases)
            notes.append(f"seed {ctx.seed}, {ctx.fuzz_cases} case(s) per function")
        else:
            raise KeyError(tid)
    except SpecError as exc:
        return TechniqueResult(id=tid, family=FAMILY_OF[tid], bar=BAR, ok=False,
                               notes=f"spec error: {exc}")
    rec = record(spec, cases, time_limit_s=ctx.time_limit_s * 10)
    results = compare(rec.calls, ctx, rec.groups)
    if tid == "fuzz" and results:
        notes += _shrink_all(spec, ctx, rec, results)
    if tid == "pairwise" and metric is not None:
        notes.append(f"the rows cover {metric.hit} of {metric.total} value pairs")
    out = finish(tid, ctx, rec, results, bar=BAR, notes=notes, metric=metric,
                 generated=len(cases))
    if tid in ("state", "pairwise") and metric is not None and metric.hit < metric.total:
        out.ok = False
    return out


def _shrink_all(spec: Spec, ctx: QAContext, rec: Recording,
                results: Sequence[Result]) -> list[str]:
    notes: list[str] = []
    still = _mismatch_oracle(spec, ctx)
    shrunk: list[Call] = []
    seen: set[tuple[str, str]] = set()
    for r, c in zip(results, rec.cases, strict=True):
        if r.ok:
            continue
        key = (c.fn, r.kind)
        if key in seen or len(seen) >= 5:
            continue
        seen.add(key)
        small = shrink(c, still)
        again = record(spec, [small])
        if again.calls:
            shrunk.append(again.calls[0])
        notes.append(f"minimal failing case for {c.fn} ({r.kind}): args "
                     f"{json.dumps(small.args)[:80]} kwargs {json.dumps(small.kwargs)[:40]}")
    if shrunk:
        from pgchangeling import save_tape
        ctx.tape_dir.mkdir(parents=True, exist_ok=True)
        save_tape(ctx.tape_dir / "fuzz-min.jsonl", shrunk)
    return notes


BLACK_RUN = ("ep", "bva", "decision", "state", "usecase", "errorguess", "pairwise", "fuzz",
             "oat")

__all__ = ["ARRAYS", "BAR", "BLACK_RUN", "SpecError", "choose_array", "covers", "fuzz_value",
           "gen_bva", "gen_decision", "gen_ep", "gen_errorguess", "gen_fuzz", "gen_oat",
           "gen_pairwise", "gen_state", "gen_usecase", "ipog", "is_orthogonal", "run",
           "shortest_walk", "shrink", "shrink_candidates"]
