"""The white-box techniques: statement, branch, path, condition, MCC, MC/DC, loop, data flow
and static analysis.

`run(spec, ctx)` replays every tape (the technique tapes under `ctx.tape_dir` and the suite
tapes in `shadow/`) on the Python original in this process, twice: once under coverage.py in
branch mode (statement and branch), once under `instrument.Instrumenter` (path, condition,
MCC, MC/DC, loop, data flow). Each call's result is checked against the tape, so a pass that
measured a different behaviour is visible.

The port side: statement (and branch where the tool has it) coverage with the language's
own tool, and static analysis at a strict setting. MC/DC, MCC, condition, path, loop and
data-flow coverage are measured on the Python original only: no MC/DC tool for Go, Rust or
TypeScript is wired in here, and the port must match the original on every recorded call,
which the black-box tapes check.

Spec keys read (a mapping or an object with these attributes):

- `targets`: the ported functions, `module:qualname`.
- `original_path`: directories (relative to `ctx.root`) to put on sys.path to import them.
- `language`: the port's language (python, go, rust, typescript).
- `port_dir`: the port's directory, relative to `ctx.root`.
- `port_sources`: Python port files for ruff and mypy (default: the whole port_dir).
- `port_coverage_cmd`, `port_coverage_file`, `port_coverage_format` (lcov, goprofile,
  coveragepy): override how the port's coverage is taken.
- `reasons`: item id -> why that unreached item is acceptable. Every unreached item's id is
  in `qa/white/<technique>.json`.
- `static_suppress`: [{rule, path?, line?, reason}].
"""

from __future__ import annotations

import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pgchangeling import Call, _close, _plain, _resolve, load_tape
from pgchangeling.qa import instrument as ins
from pgchangeling.qa import static as st
from pgchangeling.qa.model import Metric, QAContext, TechniqueResult

PORT_TIMEOUT_S = 900


def _get(spec: Any, key: str, default: Any = None) -> Any:
    if isinstance(spec, Mapping):
        return spec.get(key, default)
    value = getattr(spec, key, default)
    return default if value is None else value


LANGUAGES = {"node": "typescript", "ts": "typescript", "js": "typescript"}


def config(spec: Any) -> dict[str, Any]:
    """The keys this runner reads, from a plain mapping or from `qa.spec.Spec` (its
    `[package]` table, its functions' targets, and its `[white]` table, which wins)."""
    if isinstance(spec, Mapping):
        cfg = dict(spec)
    else:
        pkg = getattr(spec, "package", None)
        cfg = {"targets": list(getattr(spec, "targets", []) or [])}
        if pkg is not None:
            cfg["language"] = pkg.language
            cfg["original_path"] = pkg.original_path
            cfg["port_cmd"] = list(pkg.port_cmd)
            cfg["port_sources"] = list(pkg.port_src)
            cfg["port_dir"] = "."
        cfg["not_applicable"] = dict(getattr(spec, "not_applicable", {}) or {})
        cfg.update(getattr(spec, "white", {}) or {})
    op = cfg.get("original_path", [])
    cfg["original_path"] = [op] if isinstance(op, str) else list(op or [])
    lang = str(cfg.get("language", "") or "").lower()
    cfg["language"] = LANGUAGES.get(lang, lang)
    return cfg


# --- replaying the tapes on the original -------------------------------------------------------

@dataclass
class Replay:
    calls: int = 0
    reproduced: int = 0
    skipped: int = 0  # calls to functions that are not targets
    differ: list[str] = field(default_factory=list)


def _tapes(ctx: QAContext) -> list[Path]:
    """Every tape the port is held to: the technique tapes under ``shadow/qa`` and the
    suite tapes in ``shadow`` (the same set regression, mutation and artifact replay)."""
    found = sorted(ctx.tape_dir.glob("*.jsonl")) if ctx.tape_dir.is_dir() else []
    shadow = ctx.root / "shadow"
    if shadow.is_dir():
        found += sorted(shadow.glob("*.jsonl"))
    return found


def _set_state(call: Call) -> None:
    for name, value in (call.state or {}).items():
        if ":" not in name:
            continue
        owner, attr, current = _resolve(name)
        if isinstance(current, set | frozenset) and isinstance(value, list):
            value = type(current)(value)
        setattr(owner, attr, value)


def replay_original(targets: Sequence[str], tapes: Sequence[Path]) -> Replay:
    out = Replay()
    wanted = set(targets)
    for tape in tapes:
        for call in load_tape(tape):
            if call.fn not in wanted:
                out.skipped += 1
                continue
            out.calls += 1
            _set_state(call)
            fn = _resolve(call.fn)[2]
            try:
                got = _plain(fn(*call.args, **call.kwargs))
                err = None
            except Exception as exc:
                got, err = None, type(exc).__name__
            if err == call.error and (err is not None or _close(call.result, got) is None):
                out.reproduced += 1
            elif len(out.differ) < 20:
                out.differ.append(f"{tape.name}: {call.fn}{tuple(call.args)}")
    return out


@contextmanager
def _on_path(paths: Sequence[Path]) -> Iterator[None]:
    added = [str(p) for p in paths if str(p) not in sys.path]
    sys.path[:0] = added
    importlib.invalidate_caches()
    try:
        yield
    finally:
        for p in added:
            if p in sys.path:
                sys.path.remove(p)


# --- coverage.py on the original ---------------------------------------------------------------

@dataclass
class Span:
    target: str
    file: str
    rel: str
    first: int
    last: int


def _spans(targets: Sequence[str], root: Path) -> tuple[list[Span], dict[str, str]]:
    import inspect

    spans: list[Span] = []
    failed: dict[str, str] = {}
    for t in targets:
        try:
            _, fn = ins._function_of(t)
            file = inspect.getsourcefile(fn) or ""
            model = ins.analyze(Path(file).read_text(encoding="utf-8"),
                                t.partition(":")[2], target=t, file=file)[0]
        except (LookupError, OSError, TypeError, ImportError, AttributeError) as exc:
            failed[t] = str(exc)
            continue
        spans.append(Span(t, file, _rel(file, root), model.first_line, model.last_line))
    return spans, failed


def _rel(path: str, root: Path) -> str:
    try:
        return Path(path).resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path


@dataclass
class OriginalCoverage:
    tool: str = ""
    lines_hit: int = 0
    lines_total: int = 0
    branches_hit: int = 0
    branches_total: int = 0
    missing_lines: list[dict[str, Any]] = field(default_factory=list)
    missing_branches: list[dict[str, Any]] = field(default_factory=list)


def _coverage_of(spans: Sequence[Span], raw: Mapping[str, Any]) -> OriginalCoverage:
    out = OriginalCoverage()
    files = {str(Path(k).resolve()): v for k, v in raw.get("files", {}).items()}
    for sp in spans:
        data = files.get(str(Path(sp.file).resolve()), {})

        def inside(n: int, sp: Span = sp) -> bool:
            return sp.first <= n <= sp.last

        run_l = [n for n in data.get("executed_lines", []) if inside(n)]
        miss_l = [n for n in data.get("missing_lines", []) if inside(n)]
        run_b = [b for b in data.get("executed_branches", []) if inside(b[0])]
        miss_b = [b for b in data.get("missing_branches", []) if inside(b[0])]
        if not data:  # the file never ran: every line of the function is missing
            miss_l = list(range(sp.first, sp.last + 1))
        out.lines_hit += len(run_l)
        out.lines_total += len(run_l) + len(miss_l)
        out.branches_hit += len(run_b)
        out.branches_total += len(run_b) + len(miss_b)
        out.missing_lines += [{"id": f"{sp.rel}:{n}", "target": sp.target, "line": n}
                              for n in sorted(miss_l)]
        out.missing_branches += [
            {"id": f"{sp.rel}:{a}->{'exit' if b < 0 else b}", "target": sp.target,
             "from": a, "to": b} for a, b in sorted(miss_b)]
    return out


def coverage_original(targets: Sequence[str], spans: Sequence[Span], tapes: Sequence[Path]
                      ) -> tuple[OriginalCoverage, Replay]:
    import coverage

    files = sorted({sp.file for sp in spans})
    cov = coverage.Coverage(branch=True, include=files, data_file=None, config_file=False,
                            messages=False)
    cov.start()
    try:
        rep = replay_original(targets, tapes)
    finally:
        cov.stop()
    fd, tmp = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    try:
        cov.json_report(outfile=tmp, ignore_errors=True)
        raw = json.loads(Path(tmp).read_text(encoding="utf-8"))
    finally:
        os.unlink(tmp)
    out = _coverage_of(spans, raw)
    out.tool = f"coverage.py {coverage.__version__} --branch"
    return out, rep


# --- the port's coverage -----------------------------------------------------------------------

@dataclass
class PortCoverage:
    available: bool = False
    why_not: str = ""
    tool: str = ""
    unit: str = "lines"
    lines_hit: int = 0
    lines_total: int = 0
    branches_hit: int = 0
    branches_total: int = 0
    unreached: list[dict[str, Any]] = field(default_factory=list)
    command: str = ""


def parse_lcov(path: Path, root: Path) -> PortCoverage:
    out = PortCoverage(available=True, tool="lcov")
    current = ""
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("SF:"):
            current = _rel(line[3:], root) if Path(line[3:]).is_absolute() else line[3:]
        elif line.startswith("DA:"):
            n, hits = line[3:].split(",")[:2]
            out.lines_total += 1
            if int(hits) > 0:
                out.lines_hit += 1
            else:
                out.unreached.append({"file": current, "line": int(n)})
        elif line.startswith("BRDA:"):
            taken = line.split(",")[-1]
            out.branches_total += 1
            if taken not in ("-", "0"):
                out.branches_hit += 1
    return out


def parse_go_profile(path: Path) -> PortCoverage:
    """go test -coverprofile: Go counts statements per basic block and has no branch mode."""
    out = PortCoverage(available=True, tool="go cover", unit="statements")
    blocks: dict[tuple[str, int, int], tuple[int, int]] = {}
    for line in path.read_text(encoding="utf-8").splitlines()[1:]:
        try:
            loc, stmts_s, count_s = line.rsplit(" ", 2)
            name, _, rng = loc.rpartition(":")
            start, end = rng.split(",")
            key = (name, int(start.split(".")[0]), int(end.split(".")[0]))
            n_stmts, n_count = int(stmts_s), int(count_s)
        except ValueError:
            continue
        old = blocks.get(key, (n_stmts, 0))
        blocks[key] = (n_stmts, old[1] + n_count)  # several packages may repeat it
    for (name, a, b), (stmts, count) in sorted(blocks.items()):
        out.lines_total += stmts
        if count > 0:
            out.lines_hit += stmts
        else:
            out.unreached.append({"file": name, "line": a, "end_line": b})
    return out


def _coveragepy_json(path: Path, root: Path) -> PortCoverage:
    raw = json.loads(path.read_text(encoding="utf-8"))
    out = PortCoverage(available=True, tool="coverage.py --branch")
    for name, data in sorted(raw.get("files", {}).items()):
        s = data["summary"]
        out.lines_hit += int(s["covered_lines"])
        out.lines_total += int(s["num_statements"])
        out.branches_hit += int(s.get("covered_branches", 0))
        out.branches_total += int(s.get("num_branches", 0))
        out.unreached += [{"file": _rel(name, root), "line": int(n)}
                          for n in data.get("missing_lines", [])]
    return out


def _sh(argv: Sequence[str], cwd: Path, env: Mapping[str, str] | None = None,
        stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True, input=stdin,
                          timeout=PORT_TIMEOUT_S, env={**os.environ, **(env or {})},
                          check=False)


def _llvm_env() -> dict[str, str]:
    """cargo-llvm-cov needs llvm-cov and llvm-profdata; without rustup's llvm-tools, use a
    Homebrew LLVM when there is one."""
    if shutil.which("rustup") or os.environ.get("LLVM_COV"):
        return {}
    for prefix in ("/opt/homebrew/opt/llvm/bin", "/usr/local/opt/llvm/bin"):
        if (Path(prefix) / "llvm-cov").exists():
            return {"LLVM_COV": f"{prefix}/llvm-cov",
                    "LLVM_PROFDATA": f"{prefix}/llvm-profdata"}
    return {}


def port_coverage(language: str, port_dir: Path, *, spec: Any = None,
                  ctx: QAContext | None = None) -> PortCoverage:
    lang = language.lower()
    with tempfile.TemporaryDirectory() as tmp_s:
        tmp = Path(tmp_s)
        custom = _get(spec, "port_coverage_cmd") if spec is not None else None
        if custom:
            argv = [str(a).replace("{out}", str(tmp / "cov")) for a in custom]
            p = _sh(argv, port_dir)
            fmt = _get(spec, "port_coverage_format", "lcov")
            file = Path(str(_get(spec, "port_coverage_file", tmp / "cov")).replace(
                "{out}", str(tmp / "cov")))
            if not file.is_absolute():
                file = port_dir / file
            if not file.exists():
                return PortCoverage(why_not=f"the coverage command exited {p.returncode} and "
                                    f"wrote no {file.name}: {p.stderr.strip()[-300:]}")
            cov = (parse_go_profile(file) if fmt == "goprofile" else
                   _coveragepy_json(file, port_dir) if fmt == "coveragepy" else
                   parse_lcov(file, port_dir))
            cov.command = " ".join(argv)
            return cov
        if lang == "go":
            if not shutil.which("go"):
                return PortCoverage(why_not="go is not installed.")
            out = tmp / "cover.out"
            p = _sh(["go", "test", f"-coverprofile={out}", "./..."], port_dir)
            if not out.exists():
                return PortCoverage(why_not=f"go test exited {p.returncode}: "
                                    f"{(p.stderr or p.stdout).strip()[-300:]}")
            cov = parse_go_profile(out)
            cov.tool = st.tool_version(["go", "version"]) + " test -coverprofile"
            cov.command = "go test -coverprofile=cover.out ./..."
            if p.returncode != 0:
                cov.why_not = f"go test exited {p.returncode}"
            return cov
        if lang == "rust":
            if not shutil.which("cargo"):
                return PortCoverage(why_not="cargo is not installed.")
            version = st.tool_version(["cargo", "llvm-cov", "--version"])
            if not version:
                return PortCoverage(why_not="cargo-llvm-cov is not installed and `cargo "
                                    "install cargo-llvm-cov` was not run here.")
            out = tmp / "lcov.info"
            p = _sh(["cargo", "llvm-cov", "--lcov", "--output-path", str(out)], port_dir,
                    env=_llvm_env())
            if not out.exists():
                return PortCoverage(why_not=f"cargo llvm-cov exited {p.returncode}: "
                                    f"{p.stderr.strip()[-300:]}")
            cov = parse_lcov(out, port_dir)
            cov.tool, cov.command = version, "cargo llvm-cov --lcov"
            return cov
        if lang in ("typescript", "ts", "javascript", "js"):
            if not shutil.which("node"):
                return PortCoverage(why_not="node is not installed.")
            out = tmp / "lcov.info"
            p = _sh(["node", "--test", "--experimental-test-coverage",
                     "--test-reporter=lcov", f"--test-reporter-destination={out}"], port_dir)
            if not out.exists():
                return PortCoverage(why_not=f"node --test exited {p.returncode}: "
                                    f"{p.stderr.strip()[-300:]}")
            cov = parse_lcov(out, port_dir)
            cov.tool = "node " + st.tool_version(["node", "--version"]) + \
                " --experimental-test-coverage"
            cov.command = "node --test --experimental-test-coverage --test-reporter=lcov"
            return cov
        if lang == "python":
            return _python_port_coverage(port_dir, tmp, ctx)
    return PortCoverage(why_not=f"no coverage tool is set up for {language!r}.")


def _python_port_coverage(port_dir: Path, tmp: Path, ctx: QAContext | None) -> PortCoverage:
    """Run the port under coverage.py while every tape is fed to it on stdin."""
    cmd = list(ctx.port_cmd) if ctx else []
    if not cmd or "python" not in Path(cmd[0]).name:
        return PortCoverage(why_not="the port command is not a Python interpreter running "
                            "the port, so coverage.py cannot wrap it.")
    assert ctx is not None
    data = tmp / ".coverage"
    requests = []
    for tape in _tapes(ctx):
        for call in load_tape(tape):
            req: dict[str, Any] = {"fn": call.fn, "args": call.args, "kwargs": call.kwargs}
            if call.state is not None:
                req["state"] = call.state
            requests.append(json.dumps(req))
    argv = [cmd[0], "-m", "coverage", "run", "--branch", f"--data-file={data}",
            f"--source={port_dir}", *cmd[1:]]
    _sh(argv, ctx.root, stdin="\n".join(requests) + "\n")
    out = tmp / "cov.json"
    p = _sh([cmd[0], "-m", "coverage", "json", f"--data-file={data}", "-o", str(out)],
            ctx.root)
    if not out.exists():
        return PortCoverage(why_not=f"coverage.py wrote no report: {p.stderr.strip()[-300:]}")
    cov = _coveragepy_json(out, ctx.root)
    cov.command = "coverage run --branch " + " ".join(cmd[1:]) + " < tapes"
    return cov


# --- judging -------------------------------------------------------------------------------

def _with_reasons(items: Sequence[dict[str, Any]], reasons: Mapping[str, str]
                  ) -> tuple[list[dict[str, Any]], int]:
    out = []
    missing = 0
    for it in items:
        reason = str(reasons.get(it["id"], "")).strip()
        out.append({**it, "reason": reason})
        if not reason:
            missing += 1
    return out, missing


def portable(value: Any, root: Path) -> Any:
    """``value`` with every path under ``root`` made relative to it and the home directory
    written as ``~``, so a report records no absolute path from the machine that ran it."""
    if isinstance(value, str):
        for base in dict.fromkeys((str(root.resolve()), str(root))):
            value = value.replace(base + os.sep, "").replace(base + "/", "")
            value = re.sub(re.escape(base) + r"(?![\w.-])", ".", value)
        home = str(Path.home())
        return value.replace(home, "~") if len(home) > 1 else value
    if isinstance(value, Mapping):
        return {k: portable(v, root) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [portable(v, root) for v in value]
    return value


def _write(ctx: QAContext, tid: str, doc: Mapping[str, Any]) -> str:
    d = ctx.qa_dir / "white"
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{tid}.json"
    path.write_text(json.dumps(portable(doc, ctx.root), indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")
    return _rel(str(path), ctx.root)


def _listing(items: Sequence[dict[str, Any]], limit: int = 8) -> str:
    shown = ", ".join(f"{it['id']}" + ("" if it.get("reason") else " (no reason)")
                      for it in items[:limit])
    return shown + (f", and {len(items) - limit} more" if len(items) > limit else "")


def _result(tid: str, *, side: str, metric: Metric, bar: str, items: Sequence[dict[str, Any]],
            missing: int, replay: Replay, ctx: QAContext, detail: Mapping[str, Any],
            extra: str = "", ok_extra: bool = True) -> TechniqueResult:
    path = _write(ctx, tid, detail)
    notes = [f"{metric.hit} of {metric.total} {metric.name}."]
    if metric.total == 0 and replay.calls:
        notes.append("The ported functions have none, so the bar holds with nothing to "
                     "measure.")
    if items:
        notes.append(f"Unreached, {missing} without a reason: {_listing(items)}.")
    if replay.calls != replay.reproduced:
        notes.append(f"{replay.calls - replay.reproduced} call(s) did not reproduce on the "
                     f"original: {'; '.join(replay.differ[:3])}.")
    if extra:
        notes.append(extra)
    notes.append(f"Detail: {path}.")
    ok = (missing == 0 and replay.calls > 0 and replay.calls == replay.reproduced
          and ok_extra)
    return TechniqueResult(id=tid, family="white", side=side,  # type: ignore[arg-type]
                           cases=replay.calls, passed=replay.reproduced, tape="shadow/qa/*.jsonl",
                           metric=metric, bar=bar, ok=ok, notes=" ".join(notes))


def run(spec: Any, ctx: QAContext) -> list[TechniqueResult]:
    spec = config(spec)
    if not ctx.port_cmd and spec.get("port_cmd"):
        ctx.port_cmd = [sys.executable if c in ("python", "python3") else str(c)
                        for c in spec["port_cmd"]]
    targets = [str(t) for t in (_get(spec, "targets", []) or [])]
    language = str(_get(spec, "language", "") or "")
    reasons: Mapping[str, str] = _get(spec, "reasons", {}) or {}
    paths = [ctx.root / p for p in (_get(spec, "original_path", []) or [])]
    port_dir_s = _get(spec, "port_dir", "")
    port_dir = ctx.root / port_dir_s if port_dir_s else None
    tapes = _tapes(ctx)
    out: list[TechniqueResult] = []
    with _on_path(paths):
        spans, failed = _spans(targets, ctx.root)
        orig, rep = coverage_original(targets, spans, tapes)
        with ins.Instrumenter([s.target for s in spans]) as inst:
            rep2 = replay_original(targets, tapes)
        measures = inst.measure()
    skipped = {**failed, **inst.skipped}
    skipped_note = ("Not measured: " + "; ".join(f"{k}: {v}" for k, v in skipped.items())
                    + ".") if skipped else ""
    if rep2.reproduced != rep.reproduced:
        skipped_note += (f" The instrumented replay reproduced {rep2.reproduced} call(s), the "
                         f"plain one {rep.reproduced}: instrumentation changed a result.")
    ctx.tools["coverage.py"] = orig.tool.split(" ")[1] if orig.tool else ""
    ok_all = not skipped and rep2.reproduced == rep.reproduced

    # port coverage
    if port_dir is not None and language:
        pc = port_coverage(language, port_dir, spec=spec, ctx=ctx)
    else:
        pc = PortCoverage(why_not="the spec names no port_dir and language.")
    if pc.available:
        port_note = (f"On the port ({pc.tool}): {pc.lines_hit} of {pc.lines_total} "
                     f"{pc.unit}" + (f", {pc.branches_hit} of {pc.branches_total} branches"
                                     if pc.branches_total else "")
                     + f"; {len(pc.unreached)} unreached block(s) listed in the detail.")
        if pc.why_not:
            port_note += f" Note: {pc.why_not}."
        ctx.tools[pc.tool.split(" ")[0] if pc.tool else "port coverage"] = pc.tool
    else:
        port_note = f"The port side was not measured: {pc.why_not}"
    side = "both" if pc.available else "original"
    port_doc = {"available": pc.available, "why_not": pc.why_not, "tool": pc.tool,
                "command": pc.command, "unit": pc.unit, "hit": pc.lines_hit,
                "total": pc.lines_total, "branches_hit": pc.branches_hit,
                "branches_total": pc.branches_total, "unreached": pc.unreached}

    # statement
    items, missing = _with_reasons(orig.missing_lines, reasons)
    out.append(_result(
        "statement", side=side, ctx=ctx, replay=rep, items=items, missing=missing,
        metric=Metric(name="lines of the ported functions run on the original",
                      hit=orig.lines_hit, total=orig.lines_total),
        bar="Every reachable line of each ported function runs on the original under the "
            "tapes, or is listed with a reason; the port's unreached lines are listed.",
        detail={"original": {"tool": orig.tool, "hit": orig.lines_hit,
                             "total": orig.lines_total, "unreached": items},
                "port": port_doc},
        extra=" ".join(x for x in (port_note, skipped_note) if x), ok_extra=ok_all))
    # branch
    items, missing = _with_reasons(orig.missing_branches, reasons)
    out.append(_result(
        "branch", side=side, ctx=ctx, replay=rep, items=items, missing=missing,
        metric=Metric(name="branches of the ported functions taken on the original",
                      hit=orig.branches_hit, total=orig.branches_total),
        bar="Every branch of each ported function is taken on the original, or listed "
            "with a reason; the port's branch coverage is reported where its tool has it.",
        detail={"original": {"tool": orig.tool, "hit": orig.branches_hit,
                             "total": orig.branches_total, "unreached": items},
                "port": port_doc},
        extra=" ".join(x for x in (port_note, skipped_note) if x), ok_extra=ok_all))

    fms = list(measures.values())
    most = max((lp["max"] for fm in fms for lp in fm.loops), default=0)
    # path
    path_items = [{"id": f"{fm.target}#{p['id']}", "target": fm.target, "path": p["path"]}
                  for fm in fms for p in fm.basis if not p["taken"]]
    items, missing = _with_reasons(path_items, reasons)
    unmapped = sum(fm.unmapped_calls for fm in fms)
    out.append(_result(
        "path", side="original", ctx=ctx, replay=rep2, items=items, missing=missing,
        metric=Metric(name="basis paths taken (V = cyclomatic complexity per function)",
                      hit=sum(fm.basis_hit for fm in fms),
                      total=sum(fm.complexity for fm in fms)),
        bar="Each ported function's basis set (V linearly independent paths, McCabe) is "
            "taken, or each path not taken is listed with a reason. Full path coverage is "
            "infinite once a loop can repeat, so the basis set is the measure.",
        detail={"functions": [{"target": fm.target, "complexity": fm.complexity,
                               "calls": fm.calls, "unmapped_calls": fm.unmapped_calls,
                               "basis": fm.basis} for fm in fms], "unreached": items},
        extra=" ".join(x for x in (
            f"{unmapped} call(s) left through an exception or a finally block and are not "
            "counted as paths." if unmapped else "", skipped_note) if x),
        ok_extra=ok_all))
    # condition
    cond_items = []
    for fm in fms:
        for c in fm.conditions:
            for value in ("true", "false"):
                if not c[value]:
                    cond_items.append({"id": f"{c['id']}:{value}", "condition": c["condition"],
                                       "decision": c["text"], "line": c["line"]})
    n_cond = sum(len(fm.conditions) for fm in fms)
    items, missing = _with_reasons(cond_items, reasons)
    out.append(_result(
        "condition", side="original", ctx=ctx, replay=rep2, items=items, missing=missing,
        metric=Metric(name="condition outcomes seen (each atomic condition true and false)",
                      hit=2 * n_cond - len(cond_items), total=2 * n_cond),
        bar="Every atomic condition in the ported functions is seen both true and false on "
            "the original, or listed with a reason.",
        detail={"conditions": [c for fm in fms for c in fm.conditions], "unreached": items},
        extra=skipped_note, ok_extra=ok_all))
    # mcc
    mcc_items = []
    hit = total = 0
    for fm in fms:
        for d in fm.mcc:
            if not d["required"]:
                continue
            total += len(d["combinations"])
            hit += len(d["combinations"]) - len(d["missing"])
            mcc_items += [{"id": f"{d['id']}:{v}", "decision": d["text"], "vector": v}
                          for v in d["missing"]]
    items, missing = _with_reasons(mcc_items, reasons)
    big = sum(1 for fm in fms for d in fm.mcc if not d["required"])
    out.append(_result(
        "mcc", side="original", ctx=ctx, replay=rep2, items=items, missing=missing,
        metric=Metric(name="condition combinations seen (short-circuit vectors, decisions "
                      "with at most 4 conditions)", hit=hit, total=total),
        bar="Every feasible combination of condition values (as Python's short-circuit "
            "evaluation can produce them) is seen for each decision with at most 4 "
            "conditions, or listed with a reason; larger decisions are reported.",
        detail={"decisions": [d for fm in fms for d in fm.mcc], "unreached": items},
        extra=" ".join(x for x in (
            f"{big} decision(s) with more than 4 conditions are reported, not required."
            if big else "", "A vector shows T, F or - (not evaluated) per condition.",
            skipped_note) if x),
        ok_extra=ok_all))
    # mcdc
    mcdc_items = [{"id": f"{c['id']}:mcdc", "condition": c["condition"], "decision": c["text"],
                   "line": c["line"]} for fm in fms for c in fm.conditions if not c["kind"]]
    items, missing = _with_reasons(mcdc_items, reasons)
    kinds = [c["kind"] for fm in fms for c in fm.conditions if c["kind"]]
    out.append(_result(
        "mcdc", side="original", ctx=ctx, replay=rep2, items=items, missing=missing,
        metric=Metric(name="conditions shown to independently affect their decision",
                      hit=n_cond - len(mcdc_items), total=n_cond),
        bar="Each atomic condition has an independence pair on the original: unique-cause "
            "MC/DC (other conditions equal, short-circuited ones as don't-care), else "
            "masking MC/DC; or it is listed with a reason. Measured on the original only.",
        detail={"conditions": [c for fm in fms for c in fm.conditions], "unreached": items},
        extra=" ".join(x for x in (
            f"{kinds.count('unique-cause')} unique-cause, {kinds.count('masking')} masking.",
            "Measured on the original only: no MC/DC tool for the port's language is wired "
            "in.", skipped_note) if x),
        ok_extra=ok_all))
    # loop
    loop_items = []
    hit = total = 0
    for fm in fms:
        for lp in fm.loops:
            for cls, seen in lp["classes"].items():
                auto = lp["infeasible"].get(cls)
                if auto:
                    continue
                total += 1
                if seen:
                    hit += 1
                else:
                    loop_items.append({"id": f"{lp['id']}:{cls}", "loop": lp["id"],
                                       "iterations": cls})
    items, missing = _with_reasons(loop_items, reasons)
    out.append(_result(
        "loop", side="original", ctx=ctx, replay=rep2, items=items, missing=missing,
        metric=Metric(name="loop iteration classes reached (0, 1, 2, many)", hit=hit,
                      total=total),
        bar="Each for and while loop in the ported functions runs 0, 1, 2 and many (3 or "
            "more) times on the original where feasible; an infeasible class is listed with "
            "a reason. Comprehensions are not counted as loops.",
        detail={"loops": [lp for fm in fms for lp in fm.loops], "unreached": items},
        extra=" ".join(x for x in (
            f"Most iterations seen in one entry: {most}.",
            skipped_note) if x),
        ok_extra=ok_all))
    # dataflow
    du_items = [{"id": p["id"], "var": p["var"], "def": p["def"], "use": p["use"],
                 "kind": p["kind"]} for fm in fms for p in fm.pairs if not p["hit"]]
    items, missing = _with_reasons(du_items, reasons)
    n_pairs = sum(len(fm.pairs) for fm in fms)
    defs = [d for fm in fms for d in fm.defs if d["has_use"]]
    defs_hit = sum(1 for d in defs if d["hit"])
    dead_defs = [d["id"] for fm in fms for d in fm.defs if not d["has_use"]]
    out.append(_result(
        "dataflow", side="original", ctx=ctx, replay=rep2, items=items, missing=missing,
        metric=Metric(name="def-use pairs exercised (all-uses: c-uses, and p-uses per "
                      "branch)", hit=n_pairs - len(du_items), total=n_pairs),
        bar="All-uses: every def-use pair of a local variable in the ported functions is "
            "exercised on the original, or listed with a reason (all-defs follows).",
        detail={"pairs": [p for fm in fms for p in fm.pairs],
                "defs": [d for fm in fms for d in fm.defs], "unreached": items},
        extra=" ".join(x for x in (
            f"All-defs: {defs_hit} of {len(defs)} definitions reach a use.",
            f"Definitions never used: {', '.join(dead_defs)}." if dead_defs else "",
            skipped_note) if x),
        ok_extra=ok_all))
    out.append(run_static(spec, ctx, language, port_dir))
    na: Mapping[str, str] = spec.get("not_applicable", {}) or {}
    return [TechniqueResult.not_applicable(r.id, na[r.id], side=r.side)
            if str(na.get(r.id, "")).strip() else r for r in out]


def run_static(spec: Any, ctx: QAContext, language: str, port_dir: Path | None
               ) -> TechniqueResult:
    bar = ("Zero findings at the strict setting on the port, or each one suppressed with a "
           "reason; every tool ran.")
    if port_dir is None or not language or not port_dir.is_dir():
        return TechniqueResult(id="static", family="white", side="port", bar=bar, ok=False,
                               notes="No port to analyse: the spec names no existing "
                               "port_dir and language.")
    sources = [str(s) for s in (_get(spec, "port_sources", []) or [])]
    res = st.run(language, port_dir, sources)
    st.apply_suppressions(res.findings, _get(spec, "static_suppress", []) or [])
    for name, version in res.tools.items():
        ctx.tools[name] = version
    path = _write(ctx, "static", {"language": res.language, "tools": res.tools,
                                  "commands": res.commands,
                                  "findings": [f.as_dict() for f in res.findings]})
    open_ = res.open_findings
    missing_tools = [k for k, v in res.tools.items() if not v]
    notes = [f"{len(open_)} open finding(s) of {len(res.findings)}."]
    notes += [f"{f.tool} {f.rule} {f.path}:{f.line} {f.message}" for f in open_[:8]]
    if len(open_) > 8:
        notes.append(f"And {len(open_) - 8} more.")
    if missing_tools:
        notes.append("Missing tools: " + ", ".join(missing_tools) + ".")
    notes.append(f"Tools: {', '.join(f'{k} {v}' for k, v in res.tools.items() if v)}.")
    notes.append(f"Detail: {path}.")
    return TechniqueResult(
        id="static", family="white", side="port", cases=len(res.commands),
        passed=len(res.commands) if not open_ else 0,
        metric=Metric(name="open findings (of all findings)", hit=len(open_),
                      total=len(res.findings)),
        bar=bar, ok=not open_ and not missing_tools, notes=" ".join(notes))


__all__ = ["PortCoverage", "Replay", "coverage_original", "parse_go_profile", "parse_lcov",
           "port_coverage", "portable", "replay_original", "run", "run_static"]
