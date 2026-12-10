"""Branch coverage of the original while a tape is recorded.

A tape proves only the calls it holds. This measures how much of the original those calls
ran: coverage.py in branch mode, scoped to the recorded modules, switched on only inside
recorded calls (plus the module's import, so its `def` lines count as run). Code that the
workload runs outside a recorded call does not count, because the tape does not drive it.

coverage.py is an optional extra; `CoverageProbe` raises `CoverageMissing` without it.
Calls made on a thread other than the one that started recording are measured only when
coverage.py traces that thread (it does with its `sysmon` core, Python 3.12 and later).
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .branches import MODULE, functions_of


class CoverageMissing(RuntimeError):
    """coverage.py is not installed."""


def coverage_path(tape: Path | str) -> Path:
    """Where the coverage of `tape` goes: `shadow/suite.jsonl` -> `shadow/suite.coverage.json`."""
    p = Path(tape)
    return p.with_name(p.stem + ".coverage.json") if p.suffix else p.with_name(
        p.name + ".coverage.json")


def scope_of(targets: Sequence[str]) -> list[str]:
    """The modules of `module:qualname` targets, in first-seen order."""
    out: list[str] = []
    for t in targets:
        mod = t.partition(":")[0]
        if mod and mod not in out:
            out.append(mod)
    return out


def _short(path: str) -> str:
    """`path` relative to the longest sys.path entry that holds it, so the report does not
    depend on where the original was installed."""
    full = os.path.abspath(path)
    best = ""
    for entry in sys.path:
        root = os.path.abspath(entry or os.getcwd())
        if full.startswith(root + os.sep) and len(root) > len(best):
            best = root
    return os.path.relpath(full, best).replace(os.sep, "/") if best else full


class CoverageProbe:
    """coverage.py over `scope` (module or package names), on only inside `during()`."""

    def __init__(self, scope: Sequence[str]) -> None:
        try:
            import coverage
        except ImportError as exc:
            raise CoverageMissing(
                "--coverage needs coverage.py; install it in the interpreter that records "
                "(pip install coverage)") from exc
        self.scope = list(scope)
        self.version = str(coverage.__version__)
        self._cov = coverage.Coverage(branch=True, source_pkgs=self.scope, data_file=None,
                                      config_file=False, messages=False)
        self._lock = threading.Lock()
        self._active = 0

    @contextmanager
    def during(self) -> Iterator[None]:
        """Measure inside the block. Nested and concurrent blocks share one measurement."""
        with self._lock:
            self._active += 1
            if self._active == 1:
                self._cov.start()
        try:
            yield
        finally:
            with self._lock:
                self._active -= 1
                if self._active == 0:
                    self._cov.stop()

    def report(self) -> dict[str, Any]:
        """Lines and branches run, overall and per file, with what never ran: each missed
        branch with its file, line pair and enclosing function (coverage.py's function
        regions), and each function's branches run."""
        fd, tmp = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        try:
            self._cov.json_report(outfile=tmp, ignore_errors=True)
            raw = json.loads(Path(tmp).read_text(encoding="utf-8"))
        finally:
            os.unlink(tmp)
        files: dict[str, Any] = {}
        missed: list[dict[str, Any]] = []
        lines = [0, 0]
        branches = [0, 0]
        for name, data in sorted(raw.get("files", {}).items(), key=lambda kv: _short(kv[0])):
            s = data["summary"]
            fl = [int(s["covered_lines"]), int(s["num_statements"])]
            fb = [int(s.get("covered_branches", 0)), int(s.get("num_branches", 0))]
            lines = [lines[0] + fl[0], lines[1] + fl[1]]
            branches = [branches[0] + fb[0], branches[1] + fb[1]]
            short = _short(name)
            regions = functions_of(data)
            files[short] = {
                "lines": fl, "branches": fb,
                "missing_lines": sorted(int(n) for n in data.get("missing_lines", [])),
                "missing_branches": sorted([int(a), int(b)]
                                           for a, b in data.get("missing_branches", [])),
                "functions": {q: [t - len(m), t] for q, (t, m) in regions.items()},
            }
            owner = {arc: q for q, (_, m) in regions.items() for arc in m}
            missed += [{"file": short, "arc": list(arc), "function": owner.get(arc, MODULE)}
                       for arc in sorted(map(tuple, files[short]["missing_branches"]))]
        return {"tool": f"coverage.py {self.version} --branch", "scope": self.scope,
                "lines": lines, "branches": branches, "files": files,
                "missed_branches": missed}


def write_report(path: Path | str, report: dict[str, Any]) -> None:
    Path(path).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


__all__ = ["CoverageMissing", "CoverageProbe", "coverage_path", "scope_of", "write_report"]
