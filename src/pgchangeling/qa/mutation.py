"""Mutation testing of the port, driven by every release-testing tape.

It reuses :mod:`pgchangeling.mutate`: one small change to the port's source at a time, a
rebuild, and a replay of every tape. A surviving mutant must be classified in the spec as
``equivalent`` or ``unreachable`` with a reason::

    [[survivor]]
    where = "port.py:12"
    change = "< -> <="
    class = "equivalent"
    why = "the loop bound is never equal here: the list is never empty"

A survivor that was simply missed is not classified; the tapes get a case that kills it and
the run is repeated, so it no longer survives.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path

from pgchangeling import mutate as mu
from pgchangeling.qa.gray import all_tapes
from pgchangeling.qa.model import Metric, QAContext, TechniqueResult
from pgchangeling.qa.spec import Spec

BAR = ("the mutation score is reported and every surviving mutant is classified as "
       "equivalent or unreachable with a reason")


def no_bytecode(argv: Sequence[str]) -> list[str]:
    """``argv`` with ``-B`` after a Python interpreter. Python trusts a cached ``.pyc`` when
    the source's size and whole-second mtime agree, so a same-size mutant written and
    restored within one second can run stale bytecode and survive by accident."""
    out = list(argv)
    if out and Path(out[0]).name.startswith("python") and "-B" not in out[1:2]:
        out.insert(1, "-B")
    return out


def node_modules_links(root: Path) -> list[str]:
    """Each ``node_modules`` beside a ``package.json`` (outside other node_modules), relative
    to ``root``: linked into every mutant's copy, which leaves them out, so a build that needs
    the package's tools (tsc) still runs."""
    out = []
    for d, dirs, files in os.walk(root):
        here = Path(d)
        if "package.json" in files and "node_modules" in dirs:
            out.append((here / "node_modules").relative_to(root).as_posix())
        dirs[:] = [x for x in dirs if x != "node_modules" and not x.startswith(".")]
    return sorted(out)


def mutation(spec: Spec, ctx: QAContext, *, jobs: int | None = None) -> TechniqueResult:
    files = spec.package.port_src
    if not ctx.port_cmd or not files:
        return TechniqueResult(id="mutation", family="white", side="port", bar=BAR, ok=False,
                               notes="needs a port command and [package] port_src")
    tapes = [t.resolve().relative_to(ctx.root.resolve()) for t in all_tapes(ctx)]
    if not tapes:
        return TechniqueResult(id="mutation", family="white", side="port", bar=BAR, ok=False,
                               notes="no tapes to drive the mutants; run the black-box "
                                     "techniques first")
    plan = mu.Plan(root=ctx.root.resolve(), files=list(files), build=spec.package.build,
                   replay=no_bytecode(ctx.port_cmd), tapes=tapes, timeout_s=10.0,
                   link=node_modules_links(ctx.root.resolve()),
                   ignore=[".git", ".venv", "node_modules", "target", "__pycache__", "dist"])
    workers = jobs or max(1, min(8, (os.cpu_count() or 2) // 2))
    try:
        rep = mu.run(plan, jobs=workers)
    except (RuntimeError, ValueError) as exc:
        return TechniqueResult(id="mutation", family="white", side="port", bar=BAR, ok=False,
                               notes=f"mutation run failed: {exc}")
    m = rep["mutation"]
    known = {(s.where, s.change): s for s in spec.survivors}
    known_where = {s.where: s for s in spec.survivors if not s.change}
    unclassified: list[str] = []
    classified: list[str] = []
    for s in m["survivors"]:
        c = known.get((s["where"], s["change"])) or known_where.get(s["where"])
        if c is None:
            unclassified.append(f"{s['where']} {s['change']}")
        else:
            classified.append(f"{s['where']} {s['change']}: {c.kind}, {c.why}")
    judged = m["killed"] + m["survived"]
    score = "n/a" if m["score"] is None else f"{m['score'] * 100:.1f}%"
    notes = [f"{m['mutants']} mutant(s): {m['killed']} killed, {m['survived']} survived, "
             f"{m['unviable']} unviable, {m['timeout']} timed out; score {score}"]
    notes += [f"classified survivor {c}" for c in classified]
    notes += [f"UNCLASSIFIED survivor {u}" for u in unclassified]
    if m["timeout"]:
        notes.append("timed-out mutants count as neither killed nor survived")
    return TechniqueResult(
        id="mutation", family="white", side="port", cases=m["mutants"], passed=m["killed"],
        tape="shadow/qa/*.jsonl",
        metric=Metric(name="mutants killed", hit=m["killed"], total=judged),
        bar=BAR, ok=judged > 0 and not unclassified, notes="\n".join(notes))


__all__ = ["BAR", "mutation"]
