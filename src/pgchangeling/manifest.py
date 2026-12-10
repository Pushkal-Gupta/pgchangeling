"""`shadow/verification.json`: what was measured about a port, kept next to its tapes.

`write` fills in what can be computed (each tape's sha256, its calls, and how many the
port matched, by replaying it or from a saved replay report), merges coverage reports and a
mutation report, and keeps every field a person wrote. `check` recomputes the same numbers
and fails when a tape's hash or counts no longer agree with the file. Both validate the
file against `verification.schema.json`, which ships with the package.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import branches as br

ROLES = ("suite", "random", "holdout", "edge", "fuzz")
SCHEMA_PATH = Path(__file__).with_name("verification.schema.json")


def schema() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    return data


# --- a small validator for the parts of JSON Schema the contract uses -----------------------

_TYPES: dict[str, tuple[type, ...]] = {
    "object": (dict,), "array": (list,), "string": (str,), "integer": (int,),
    "number": (int, float), "boolean": (bool,), "null": (type(None),)}


def _type_ok(value: Any, name: str) -> bool:
    if isinstance(value, bool) and name in ("integer", "number"):
        return False
    return isinstance(value, _TYPES[name])


def validate(doc: Any, sch: Mapping[str, Any] | None = None, path: str = "$") -> list[str]:
    """Every way `doc` breaks the schema, as `path: problem` lines; empty when it fits."""
    sch = schema() if sch is None else sch
    errors: list[str] = []
    want = sch.get("type")
    if want is not None:
        names = [want] if isinstance(want, str) else list(want)
        if not any(_type_ok(doc, n) for n in names):
            return [f"{path}: expected {' or '.join(names)}, got {type(doc).__name__}"]
    if "enum" in sch and doc not in sch["enum"]:
        errors.append(f"{path}: {doc!r} is not one of {sch['enum']}")
    if "pattern" in sch and isinstance(doc, str) and not re.search(sch["pattern"], doc):
        errors.append(f"{path}: {doc!r} does not match {sch['pattern']}")
    if isinstance(doc, dict):
        for key in sch.get("required", []):
            if key not in doc:
                errors.append(f"{path}: missing {key!r}")
        props = sch.get("properties", {})
        extra = sch.get("additionalProperties", True)
        for key, value in doc.items():
            if key in props:
                errors += validate(value, props[key], f"{path}.{key}")
            elif isinstance(extra, dict):
                errors += validate(value, extra, f"{path}.{key}")
            elif extra is False:
                errors.append(f"{path}: unexpected {key!r}")
    if isinstance(doc, list) and "items" in sch:
        for i, item in enumerate(doc):
            errors += validate(item, sch["items"], f"{path}[{i}]")
    return errors


# --- measuring tapes ------------------------------------------------------------------------

def sha256(path: Path | str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def count_calls(path: Path | str) -> int:
    from . import load_tape

    return len(load_tape(path))


def matched_from_report(report: Mapping[str, Any]) -> tuple[int, int]:
    """(calls, matched) from the JSON a replay writes with `--out`."""
    calls = int(report["calls"])
    failed = sum(len(g.get("results", [])) for g in report.get("groups", []))
    return calls, calls - failed


def matched_by_replay(tape: Path, command: Sequence[str], cwd: Path,
                      timeout_s: float = 30.0) -> tuple[int, int]:
    from . import Adapter, load_tape, replay

    results = replay(load_tape(tape), Adapter(command, cwd=cwd, timeout_s=timeout_s))
    return len(results), sum(r.ok for r in results)


def role_of(path: Path | str) -> str | None:
    """The role a tape's name gives: `shadow/holdout.jsonl` is a holdout tape."""
    stem = Path(path).stem.lower()
    for role in ROLES:
        if stem == role or stem.startswith(role + "-") or stem.startswith(role + "_"):
            return role
    return None


def measure(root: Path, tapes: Sequence[Path], *, roles: Mapping[str, str] | None = None,
            command: Sequence[str] | None = None, reports: Mapping[str, Path] | None = None,
            timeout_s: float = 30.0) -> list[dict[str, Any]]:
    """One entry per tape: file (relative to `root`), role, sha256, calls and, when a replay
    command or report is given, matched."""
    roles = dict(roles or {})
    reports = dict(reports or {})
    out: list[dict[str, Any]] = []
    for tape in tapes:
        full = tape if tape.is_absolute() else root / tape
        rel = full.resolve().relative_to(root.resolve()).as_posix()
        role = roles.get(rel) or roles.get(full.name) or role_of(full)
        if role is None:
            raise ValueError(f"{rel}: give its role with --role {full.name}=<"
                             + "|".join(ROLES) + ">")
        entry: dict[str, Any] = {"file": rel, "role": role, "sha256": sha256(full),
                                 "calls": count_calls(full)}
        report = reports.get(rel) or reports.get(full.name)
        if report is not None:
            calls, matched = matched_from_report(json.loads(Path(report).read_text("utf-8")))
            if calls != entry["calls"]:
                raise ValueError(f"{rel}: the report has {calls} calls, the tape "
                                 f"{entry['calls']}")
            entry["matched"] = matched
        elif command:
            _, entry["matched"] = matched_by_replay(full, command, root, timeout_s)
        out.append(entry)
    return out


# --- coverage and mutation ------------------------------------------------------------------

def merge_coverage(reports: Mapping[str, Mapping[str, Any]],
                   old: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The `coverage` field from per-tape coverage reports (keyed by tape file): what all the
    tapes ran together, and each tape alone. A line counts as run when any tape ran it."""
    old = dict(old or {})
    first = next(iter(reports.values()))
    files: dict[str, dict[str, Any]] = {}
    for rep in reports.values():
        for name, f in rep.get("files", {}).items():
            cur = files.setdefault(name, {
                "lines": f["lines"][1], "branches": f["branches"][1],
                "missing_lines": {int(n) for n in f["missing_lines"]},
                "missing_branches": {tuple(b) for b in f["missing_branches"]}})
            cur["missing_lines"] &= {int(n) for n in f["missing_lines"]}
            cur["missing_branches"] &= {tuple(b) for b in f["missing_branches"]}
    lt = sum(f["lines"] for f in files.values())
    bt = sum(f["branches"] for f in files.values())
    lm = sum(len(f["missing_lines"]) for f in files.values())
    bm = sum(len(f["missing_branches"]) for f in files.values())
    out: dict[str, Any] = {
        "tool": first["tool"],
        "scope": sorted({s for r in reports.values() for s in r.get("scope", [])}),
        "lines": [lt - lm, lt], "branches": [bt - bm, bt],
        "by_tape": {tape: {"lines": r["lines"], "branches": r["branches"]}
                    for tape, r in reports.items()},
    }
    if "missed" in old:
        out["missed"] = old["missed"]  # a person's notes
    for key in ("not_ported", "ported"):
        if key in old:
            out[key] = old[key]
    regs = br.regions_from_reports(reports.values())
    if regs is not None:
        declared = [{k: v for k, v in e.items() if k != "branches"}
                    for e in old.get("not_ported", [])]
        got = br.split({k: v["missing_branches"] for k, v in files.items()},
                       {k: v["branches"] for k, v in files.items()}, regs, declared)
        if declared:
            out["not_ported"] = got["not_ported"]
        ported = got["ported"]
        ported["missed"] = br.keep_verdicts(ported["missed"],
                                            (old.get("ported") or {}).get("missed", []))
        out["ported"] = ported
    return out


# what a mutate run writes; an old value of one of these is the old run's, never a note
_RUN_KEYS = frozenset({"tool", "driven_by", "mutants", "killed", "survived", "unviable",
                       "timeout", "equivalent", "equivalence", "score", "by_tape",
                       "operators", "sampled", "survivors"})


def _ident(s: Mapping[str, Any]) -> tuple[str, str, int | None]:
    col = s.get("col")
    return (s["where"], s["change"], col if isinstance(col, int) else None)


def merge_mutation(new: Mapping[str, Any], old: Mapping[str, Any] | None = None
                   ) -> dict[str, Any]:
    """`new` (a mutate report's `mutation`), keeping each survivor's `why` a person wrote
    and any key a person added that a run never writes (a reviewed score, its rule).

    A reason goes to the survivor of the same mutant: file, line, column and change. Two
    mutants on one line with the same change differ only in their column, so an old entry
    without a column is carried only when exactly one old and one new survivor have its
    file, line and change; one it cannot place for certain is dropped, never guessed."""
    olds = [s for s in (old or {}).get("survivors", []) if "why" in s]
    news = list(new.get("survivors", []))
    exact = {_ident(s): s["why"] for s in olds if _ident(s)[2] is not None}
    loose: dict[tuple[str, str], list[str]] = {}
    for s in olds:
        if _ident(s)[2] is None:
            loose.setdefault((s["where"], s["change"]), []).append(s["why"])
    twins = Counter((s["where"], s["change"]) for s in news)
    out = {**{k: v for k, v in (old or {}).items() if k not in new and k not in _RUN_KEYS},
           **new}
    merged = []
    for s in news:
        key = _ident(s)
        why = exact.get(key) if key[2] is not None else None
        place = (s["where"], s["change"])
        if why is None and len(loose.get(place, [])) == 1 and twins[place] == 1:
            why = loose[place][0]
        merged.append({**s, **({"why": why} if why is not None else {})})
    out["survivors"] = merged
    return out


# --- the file -------------------------------------------------------------------------------

def load(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def dump(path: Path, doc: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def write(path: Path, *, port: str, tapes: Sequence[Mapping[str, Any]],
          coverage: Mapping[str, Mapping[str, Any]] | None = None,
          mutation: Mapping[str, Any] | None = None,
          today: str | None = None) -> dict[str, Any]:
    """Update (or start) the file at `path`: measured fields replaced, the rest kept."""
    doc: dict[str, Any] = load(path) if path.exists() else {"port": port}
    doc.setdefault("port", port)
    old_tapes = {t["file"]: t for t in doc.get("tapes", [])}
    merged = []
    for t in tapes:
        keep = {k: v for k, v in old_tapes.get(t["file"], {}).items()
                if k in ("seed", "origin")}
        merged.append({"file": t["file"], "role": t["role"], "sha256": t["sha256"],
                       "calls": t["calls"],
                       **({"matched": t["matched"]} if "matched" in t else {}), **keep})
    doc["tapes"] = merged
    if coverage:
        doc["coverage"] = merge_coverage(coverage, doc.get("coverage"))
    if mutation:
        doc["mutation"] = merge_mutation(mutation, doc.get("mutation"))
    if any("matched" in t for t in tapes):
        doc["verified"] = today or _dt.date.today().isoformat()
    problems = validate(doc)
    if problems:
        raise ValueError("the result does not fit the schema:\n" + "\n".join(problems))
    dump(path, doc)
    return doc


def check(path: Path, root: Path, *, command: Sequence[str] | None = None,
          reports: Mapping[str, Path] | None = None, timeout_s: float = 30.0) -> list[str]:
    """Every way the file disagrees with the tapes on disk (and, given a replay command or
    reports, with what the port matches now). Empty when it all holds."""
    if not path.exists():
        return [f"{path}: missing"]
    doc = load(path)
    problems = validate(doc)
    for t in doc.get("tapes", []) if isinstance(doc.get("tapes"), list) else []:
        if not isinstance(t, dict) or not isinstance(t.get("file"), str):
            continue  # validate() has already said what is wrong with it
        full = root / t["file"]
        try:
            full.resolve().relative_to(root.resolve())
        except ValueError:
            problems.append(f"{t['file']}: outside the port's tree")
            continue
        if not full.exists():
            problems.append(f"{t['file']}: the tape is missing")
            continue
        if sha256(full) != t.get("sha256"):
            problems.append(f"{t['file']}: sha256 changed")
        calls = count_calls(full)
        if calls != t.get("calls"):
            problems.append(f"{t['file']}: {calls} calls, the file says {t.get('calls')}")
        rep = (reports or {}).get(t["file"]) or (reports or {}).get(full.name)
        matched: int | None = None
        if rep is not None:
            matched = matched_from_report(json.loads(Path(rep).read_text("utf-8")))[1]
        elif command:
            matched = matched_by_replay(full, command, root, timeout_s)[1]
        if matched is not None and matched != t.get("matched"):
            problems.append(f"{t['file']}: {matched} calls match, the file says "
                            f"{t.get('matched')}")
    return problems


__all__ = ["ROLES", "SCHEMA_PATH", "check", "count_calls", "measure", "merge_coverage",
           "merge_mutation", "role_of", "schema", "sha256", "validate", "write"]
