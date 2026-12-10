"""Branch coverage of the original, split into the whole modules and the code a port has.

The recorder measures every branch of the modules it is pointed at, so its figure mixes two
things: code the port deliberately leaves out (a command line, pickling, an API it does not
offer) and branches of ported code that no tape takes. A port declares what it leaves out in
its manifest, `coverage.not_ported`, one entry per file (`pkg/cli.py`) or function
(`pkg/version.py:Version.next_version`, which also covers the functions nested in it), each
with a reason. `split` then gives both figures, and names each missed branch in ported code
by its file, line pair and enclosing function, for a person to judge: reachable (a call
would take it) or unreachable (with the reason).

The enclosing function is coverage.py's own: its JSON report's function regions. A report
recorded with them carries them; for an older one, `regions` measures the original's source
with nothing run, so every branch of each function is listed as missing.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

MODULE = "<module>"
VERDICTS = ("reachable", "unreachable")

# file -> function -> (its branch count, the branches known to be in it)
Regions = dict[str, dict[str, tuple[int, set[tuple[int, int]]]]]


def where(file: str, arc: Sequence[int]) -> str:
    """`pkg/m.py:12->14`; a branch out of the function is `12->exit`, as coverage.py says."""
    a, b = int(arc[0]), int(arc[1])
    return f"{file}:{a}->{b if b > 0 else 'exit'}"


def in_scope(file: str, scope: Sequence[str]) -> bool:
    """Whether `file` (a path like `pkg/m.py`) is in a coverage scope of module names
    (`pkg`, `pkg.m`) or files (`pkg/m.py`). An empty scope holds every file."""
    if not scope:
        return True
    for s in scope:
        if s.endswith(".py"):
            if file == s:
                return True
            continue
        p = s.replace(".", "/")
        if file == p + ".py" or file.startswith(p + "/"):
            return True
    return False


def functions_of(data: Mapping[str, Any]) -> dict[str, tuple[int, list[tuple[int, int]]]]:
    """One file of coverage.py's JSON report: each function region (the module's own code
    as `<module>`), as (its branch count, its missed branches)."""
    out: dict[str, tuple[int, list[tuple[int, int]]]] = {}
    for name, f in (data.get("functions") or {}).items():
        total = int(f.get("summary", {}).get("num_branches", 0))
        out[name or MODULE] = (total, [(int(a), int(b))
                                       for a, b in f.get("missing_branches", [])])
    return out


def regions(original: Sequence[Path | str], files: Iterable[str]) -> Regions:
    """Each file's function regions with every branch in them, measured on the original's
    source (each file relative to one of `original`) with nothing run."""
    try:
        import coverage
    except ImportError as exc:
        raise RuntimeError("needs coverage.py (pip install coverage)") from exc
    wanted: dict[str, str] = {}
    sources: set[str] = set()
    for f in files:
        hit = next((Path(r) / f for r in original if (Path(r) / f).is_file()), None)
        if hit is None:
            raise ValueError(f"{f}: not found under " + ", ".join(map(str, original)))
        full = os.path.realpath(hit)
        wanted[full] = f
        sources.add(os.path.dirname(full))
    if not wanted:
        return {}
    cov = coverage.Coverage(branch=True, source=sorted(sources), data_file=None,
                            config_file=False, messages=False)
    cov.start()
    cov.stop()
    fd, tmp = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    try:
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            cov.json_report(outfile=tmp, ignore_errors=True)
        raw = json.loads(Path(tmp).read_text(encoding="utf-8"))
    finally:
        os.unlink(tmp)
    out: Regions = {f: {} for f in wanted.values()}
    for name, data in raw.get("files", {}).items():
        short = wanted.get(os.path.realpath(name))
        if short is not None:
            out[short] = {q: (t, set(m)) for q, (t, m) in functions_of(data).items()}
    return out


def regions_from_reports(reports: Iterable[Mapping[str, Any]]) -> Regions | None:
    """Regions from recorded reports that carry function regions (`functions` per file and
    `missed_branches`); None when any report lacks them."""
    out: Regions = {}
    for rep in reports:
        if "missed_branches" not in rep:
            return None
        for name, f in rep.get("files", {}).items():
            if "functions" not in f:
                return None
            cur = out.setdefault(name, {})
            for q, (_, total) in f["functions"].items():
                old = cur.get(q)
                if old is not None and old[0] != int(total):
                    raise ValueError(f"{name}:{q}: {old[0]} branches in one report, {total} "
                                     "in another")
                cur.setdefault(q, (int(total), set()))
        for m in rep["missed_branches"]:
            fn = out.setdefault(m["file"], {})
            if m["function"] not in fn:
                raise ValueError(f"{where(m['file'], m['arc'])}: in {m['function']}, which "
                                 "the report does not count")
            fn[m["function"]][1].add((int(m["arc"][0]), int(m["arc"][1])))
    return out


def _declared(file: str, fn: str, entries: Sequence[Mapping[str, Any]]) -> int | None:
    """The index of the not-ported entry that covers `fn` in `file`, if any."""
    for i, e in enumerate(entries):
        name = str(e.get("name", ""))
        f, sep, q = name.partition(":")
        if f != file:
            continue
        if not sep or fn == q or fn.startswith(q + "."):
            return i
    return None


def split(missing: Mapping[str, set[tuple[int, int]]], totals: Mapping[str, int],
          regs: Regions, not_ported: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Both figures from the branches all tapes missed (`missing`, by file) and each file's
    branch count (`totals`): `whole`, `ported` (its figure, the whole figure it was split
    from, and each missed branch in ported code), `not_ported` (the entries with their own
    figure) and `unknown` (entries that name no measured file or function)."""
    used = [0] * len(not_ported)
    np_fig = [[0, 0] for _ in not_ported]
    ported = [0, 0]
    whole = [0, 0]
    missed: list[dict[str, Any]] = []
    for file in sorted(totals):
        regs_f = regs.get(file, {})
        counted = sum(t for t, _ in regs_f.values())
        if counted != totals[file]:
            raise ValueError(f"{file}: {totals[file]} branches in the coverage report, "
                             f"{counted} in its functions; measure with the Python that "
                             "recorded the tapes")
        miss = set(missing.get(file, set()))
        whole = [whole[0] + totals[file] - len(miss), whole[1] + totals[file]]
        owner = {arc: q for q, (_, arcs) in regs_f.items() for arc in arcs}
        stray = sorted(a for a in miss if a not in owner)
        if stray:
            raise ValueError(", ".join(where(file, a) for a in stray)
                             + ": a missed branch in no function's branches")
        file_hit = [i for i, e in enumerate(not_ported) if e.get("name") == file]
        for i in file_hit:
            used[i] += 1
        for q in sorted(regs_f):
            total, _ = regs_f[q]
            gone = sorted(a for a in miss if owner[a] == q)
            k = _declared(file, q, not_ported)
            if k is not None:
                used[k] += 1
                np_fig[k] = [np_fig[k][0] + total - len(gone), np_fig[k][1] + total]
                continue
            ported = [ported[0] + total - len(gone), ported[1] + total]
            missed += [{"where": where(file, a), "function": q} for a in gone]
    return {"whole": whole,
            "ported": {"branches": ported, "of_whole": whole, "missed": missed},
            "not_ported": [{**e, "branches": np_fig[i]} for i, e in enumerate(not_ported)],
            "unknown": [str(e.get("name")) for i, e in enumerate(not_ported)
                        if not used[i]]}


def keep_verdicts(new: Sequence[Mapping[str, Any]], old: Sequence[Mapping[str, Any]]
                  ) -> list[dict[str, Any]]:
    """The new missed branches, each with the verdict a person wrote for the same branch in
    the same function; verdicts for branches no longer missed are dropped."""
    notes = {(o.get("where"), o.get("function")): o for o in old}
    out = []
    for m in new:
        o = notes.get((m["where"], m["function"]), {})
        out.append({**m, **{k: v for k, v in o.items() if k in ("verdict", "why", "call")}})
    return out


def conflicts(not_ported: Sequence[Mapping[str, Any]], api: Mapping[str, Any] | None
              ) -> list[str]:
    """Entries declaring a function not ported that the API report says the port has."""
    if not api:
        return []
    has = {str(r.get("name")) for r in api.get("names", []) if r.get("status") == "ported"}
    out = []
    for e in not_ported:
        name = str(e.get("name", ""))
        _, sep, q = name.partition(":")
        if sep and q in has:
            out.append(f"{name} is declared not ported, but the API report says the port "
                       f"has {q}")
    return out


def problems(cov: Mapping[str, Any], api: Mapping[str, Any] | None = None) -> list[str]:
    """What keeps the split from standing: a stale split, a declaration the API report
    contradicts, a miss in ported code with no verdict or a verdict with no reason."""
    out: list[str] = []
    ported = cov.get("ported")
    if not isinstance(ported, Mapping):
        return ["the manifest has no branch figure for ported code; run `branches`"]
    if list(ported.get("of_whole") or []) != list(cov.get("branches") or []):
        out.append(f"the split was made from {ported.get('of_whole')} branches, the manifest "
                   f"has {cov.get('branches')}; run `branches` again")
    out += conflicts(cov.get("not_ported") or [], api)
    for m in ported.get("missed") or []:
        tag = f"{m.get('where')} ({m.get('function')})"
        v = m.get("verdict")
        if v is None:
            out.append(f"{tag}: a missed branch in ported code has no verdict")
        elif v not in VERDICTS:
            out.append(f"{tag}: verdict {v!r} is not one of {', '.join(VERDICTS)}")
        elif not str(m.get("why", "")).strip():
            out.append(f"{tag}: verdict {v} has no reason")
    return out


def line(cov: Mapping[str, Any]) -> str:
    """The generated sentence a README carries: both figures."""
    w = cov["branches"]
    p = cov["ported"]["branches"]
    return (f"Branches run: {w[0]:,} of {w[1]:,} in the measured modules of the original, "
            f"{p[0]:,} of {p[1]:,} in ported code.")


def short(cov: Mapping[str, Any]) -> str:
    w = cov["branches"]
    p = cov["ported"]["branches"]
    return (f"branches run: {w[0]:,} of {w[1]:,} whole, {p[0]:,} of {p[1]:,} in ported "
            "code")


__all__ = ["MODULE", "VERDICTS", "Regions", "conflicts", "functions_of", "in_scope",
           "keep_verdicts", "line", "problems", "regions", "regions_from_reports", "short",
           "split", "where"]
