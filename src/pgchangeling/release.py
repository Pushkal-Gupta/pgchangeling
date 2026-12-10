"""The release gate and the outcome ledger.

`release_check` refuses a release unless every stage passes for the port as it stands:

1. **manifest**: `shadow/verification.json` still agrees with the tapes on disk;
2. **fresh differential**: the fresh-input stage (a separate generator, new seeds, the
   shared probes) passed, by running its command (`--fresh-cmd`) or reading its result
   (`shadow/fresh.json`); with neither, the stage is *required and missing*;
3. **blind review**: a review of the current source covers every survivor in the
   manifest, and no survivor is unexplained, refuted or stale;
4. **API coverage**: a coverage report of the current source is present;
5. **README check**: no finding; its detail gives both branch figures, the measured
   modules and ported code.

The ledger (`shadow/ledger.jsonl`, one JSON object a line) keeps each gate verdict, each
release and each defect found after a release. A port counts as reliable when its newest
release passed the gate and no defect has been recorded against it since; the pipeline's
rate is reliable ports over ports, with a Wilson 95% interval.
"""

from __future__ import annotations

import datetime as _dt
import importlib.util
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import branches as br
from . import manifest as mf
from . import readme_check as rc
from . import review as rv
from .mutate import _shell

STAGES = ("manifest", "fresh differential", "blind review", "API coverage", "README check")


@dataclass
class Stage:
    name: str
    status: str  # pass | fail | missing
    detail: str = ""

    def as_dict(self) -> dict[str, str]:
        return {"name": self.name, "status": self.status, "detail": self.detail}


def _load(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def manifest_stage(root: Path, file: Path) -> Stage:
    problems = mf.check(file, root)
    if problems:
        return Stage("manifest", "fail", "; ".join(problems[:5]))
    return Stage("manifest", "pass", "every tape's hash and count agree")


def fresh_stage(root: Path, *, cmd: str | None, result: Path,
                timeout_s: float = 7200.0) -> Stage:
    if cmd:
        ok, tail = _shell(cmd, root, timeout_s)
        last = (tail.strip().splitlines() or [""])[-1]
        return Stage("fresh differential", "pass" if ok else "fail", f"{cmd}: {last}"[:300])
    data = _load(result)
    if data is None:
        here = importlib.util.find_spec(f"{__package__}.fresh") is not None
        how = ("run the fresh stage and write its result there" if here else
               "no fresh-input stage is installed in this version")
        return Stage("fresh differential", "missing",
                     f"required: no result at {result} ({how}), and no --fresh-cmd")
    verdict = data.get("verdict", (data.get("fresh") or {}).get("verdict"))
    ok = verdict == "pass" or data.get("ok") is True
    return Stage("fresh differential", "pass" if ok else "fail",
                 f"{result.name}: verdict {verdict!r}")


def review_stage(root: Path, manifest: Mapping[str, Any], path: Path,
                 spec: Path | None = None) -> Stage:
    data = _load(path)
    if data is None:
        return Stage("blind review", "missing", f"required: no review at {path}")
    head = data.get("review", {})
    files = head.get("files") or []
    if not files or not all((root / f).is_file() for f in files):
        return Stage("blind review", "fail", "the review names source files that are gone")
    if rv.source_digest(root, files) != head.get("source_sha256"):
        return Stage("blind review", "fail", "the review is of another source; review again")
    mut = manifest.get("mutation") or {}
    wanted = {rv.ident(s) for s in mut.get("survivors", [])}
    done = {rv.ident(s) for s in data.get("survivors", [])}
    missing = [w for w in wanted if not any(rv.covers(w, d) for d in done)]
    joined = rv.join(data, rv.claims_from(manifest, spec), mut)
    stands = joined["review"]["stands"]
    bad = {k: v for k, v in stands.items() if k in ("refuted", "unexplained", "stale")}
    problems = []
    if missing:
        problems.append(f"{len(missing)} survivor(s) not reviewed")
    if bad:
        problems.append(", ".join(f"{v} {k}" for k, v in sorted(bad.items())))
    detail = (f"{sum(stands.values())} reviewed: "
              + ", ".join(f"{v} {k}" for k, v in sorted(stands.items())))
    if problems:
        return Stage("blind review", "fail", "; ".join(problems) + f" ({detail})")
    return Stage("blind review", "pass", detail)


def api_stage(root: Path, path: Path) -> Stage:
    data = _load(path)
    if data is None:
        return Stage("API coverage", "missing", f"required: no coverage report at {path}")
    head = data.get("api", {})
    files = head.get("files") or []
    if not files or not all((root / f).is_file() for f in files) or \
            rv.source_digest(root, files) != head.get("source_sha256"):
        return Stage("API coverage", "fail", "the report is of another source; run it again")
    flags = head.get("adapter_logic_flags") or []
    detail = head.get("line", "")
    if flags:
        detail += "; adapter computes answers for: " + ", ".join(flags)
    return Stage("API coverage", "pass", detail)


def readme_stage(root: Path, manifest: Mapping[str, Any], api: Mapping[str, Any] | None
                 ) -> tuple[Stage, list[rc.Finding]]:
    found = rc.check(root, manifest, api=api)
    cov = manifest.get("coverage")
    figures = (f"; {br.short(cov)}" if isinstance(cov, Mapping)
               and isinstance(cov.get("ported"), Mapping) and "branches" in cov else "")
    if found:
        return Stage("README check", "fail", f"{len(found)} finding(s){figures}"), found
    return Stage("README check", "pass", f"every checked claim holds{figures}"), found


def release_check(root: Path, *, file: Path | None = None, review: Path | None = None,
                  api: Path | None = None, spec: Path | None = None,
                  fresh_cmd: str | None = None, fresh_result: Path | None = None
                  ) -> dict[str, Any]:
    file = file or root / "shadow" / "verification.json"
    review = review or root / "shadow" / "review.json"
    api = api or root / "shadow" / "api.json"
    fresh_result = fresh_result or root / "shadow" / "fresh.json"
    manifest = mf.load(file) if file.is_file() else {}
    stages = [manifest_stage(root, file),
              fresh_stage(root, cmd=fresh_cmd, result=fresh_result),
              review_stage(root, manifest, review, spec),
              api_stage(root, api)]
    readme, findings = readme_stage(root, manifest, _load(api))
    stages.append(readme)
    return {"port": manifest.get("port", root.name),
            "version": rc.package_version(root),
            "allowed": all(s.status == "pass" for s in stages),
            "stages": [s.as_dict() for s in stages],
            "readme_findings": [f.as_dict() for f in findings]}


# --- the ledger ------------------------------------------------------------------------------

def ledger_path(root: Path) -> Path:
    return root / "shadow" / "ledger.jsonl"


def read_ledger(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").split("\n")
            if line.strip()]


def append(path: Path, entry: Mapping[str, Any]) -> dict[str, Any]:
    row = {"date": _dt.date.today().isoformat(), **entry}
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def record_check(path: Path, verdict: Mapping[str, Any]) -> dict[str, Any]:
    return append(path, {"event": "gate", "port": verdict["port"],
                         "version": verdict["version"], "allowed": verdict["allowed"],
                         "stages": {s["name"]: s["status"] for s in verdict["stages"]}})


def record_release(path: Path, port: str, version: str, *, gated: bool = True,
                   note: str = "") -> dict[str, Any]:
    """A release of `version`. With `gated`, refused unless the newest gate verdict for that
    version allowed it."""
    if gated:
        checks = [e for e in read_ledger(path) if e.get("event") == "gate"
                  and e.get("version") == version]
        if not checks or not checks[-1].get("allowed"):
            raise ValueError(f"{port} {version}: the release gate has not allowed this version")
    return append(path, {"event": "release", "port": port, "version": version,
                         "gated": gated, **({"note": note} if note else {})})


def record_defect(path: Path, port: str, version: str, what: str) -> dict[str, Any]:
    if not any(e.get("event") == "release" and e.get("version") == version
               for e in read_ledger(path)):
        raise ValueError(f"{port} {version}: no release of that version in the ledger")
    return append(path, {"event": "defect", "port": port, "version": version, "what": what})


def port_outcome(entries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """One port's record: its releases, the defects found after each, and whether it counts
    as reliable (newest release gated and no defect against it)."""
    releases = [e for e in entries if e.get("event") == "release"]
    defects = [e for e in entries if e.get("event") == "defect"]
    by_version = {r["version"]: [d for d in defects if d["version"] == r["version"]]
                  for r in releases}
    newest = releases[-1] if releases else None
    reliable = bool(newest and newest.get("gated") and not by_version[newest["version"]])
    return {"port": (entries[0].get("port") if entries else None),
            "releases": len(releases), "gated_releases": sum(bool(r.get("gated"))
                                                             for r in releases),
            "releases_with_defects": sum(1 for v in by_version.values() if v),
            "newest": newest["version"] if newest else None,
            "reliable": reliable}


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 1.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def pipeline(ledgers: Sequence[Path]) -> dict[str, Any]:
    ports = [port_outcome(read_ledger(p)) for p in ledgers]
    k = sum(p["reliable"] for p in ports)
    lo, hi = wilson(k, len(ports))
    return {"ports": ports, "reliable": k, "of": len(ports),
            "rate": round(k / len(ports), 4) if ports else None,
            "wilson95": [round(lo, 4), round(hi, 4)]}


__all__ = ["STAGES", "Stage", "api_stage", "append", "fresh_stage", "ledger_path",
           "manifest_stage", "pipeline", "port_outcome", "read_ledger", "readme_stage",
           "record_check", "record_defect", "record_release", "release_check",
           "review_stage", "wilson"]
