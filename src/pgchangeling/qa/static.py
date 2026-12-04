"""Static analysis of the port at a strict setting, every finding listed.

- Python: ruff with a strict rule set (`STRICT_RUFF`) and mypy --strict.
- Go: go vet and staticcheck.
- Rust: cargo clippy -- -D warnings -W clippy::pedantic.
- TypeScript: tsc --strict --noEmit, and eslint with the port's own configuration.

A tool that is missing is itself a finding: the bar is zero findings, so a check that could
not run cannot pass it. Each finding can be suppressed only with a reason
(`apply_suppressions`), and suppressed findings stay in the list.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Strict, not ALL: docstring (D), copyright (CPY), to-do (TD, FIX), commented-out code (ERA)
# and formatter-conflicting (COM812, ISC001) rules say nothing about whether the port works.
STRICT_RUFF = ["E", "W", "F", "I", "B", "UP", "SIM", "C4", "PIE", "RET", "RUF", "S", "N",
               "ANN", "BLE", "A", "PL", "PTH", "TRY", "PERF", "FURB", "ARG", "DTZ", "EM"]
TIMEOUT_S = 600


@dataclass
class Finding:
    tool: str
    rule: str
    path: str
    line: int
    message: str
    suppressed: bool = False
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"tool": self.tool, "rule": self.rule, "path": self.path, "line": self.line,
                "message": self.message, "suppressed": self.suppressed,
                "reason": self.reason}


@dataclass
class StaticResult:
    language: str
    tools: dict[str, str] = field(default_factory=dict)  # name -> version ("" = missing)
    findings: list[Finding] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)

    @property
    def open_findings(self) -> list[Finding]:
        return [f for f in self.findings if not f.suppressed]


def _run(argv: Sequence[str], cwd: Path, env: Mapping[str, str] | None = None
         ) -> subprocess.CompletedProcess[str]:
    full_env = {**os.environ, **(env or {})}
    return subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True,
                          timeout=TIMEOUT_S, env=full_env, check=False)


def tool_version(argv: Sequence[str]) -> str:
    """The first line a tool prints for its version, or "" when it cannot run."""
    try:
        p = subprocess.run(list(argv), capture_output=True, text=True, timeout=120,
                           check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    text = (p.stdout or p.stderr).strip()
    return text.splitlines()[0] if p.returncode == 0 and text else ""


def _missing(res: StaticResult, tool: str, why: str) -> None:
    res.tools[tool] = ""
    res.findings.append(Finding(tool, "tool-missing", "", 0, why))


def _python() -> list[str]:
    import sys

    return [sys.executable, "-m"]


def run_python(root: Path, sources: Sequence[str], *,
               ruff_select: Sequence[str] = STRICT_RUFF) -> StaticResult:
    res = StaticResult("python")
    files = [s for s in sources] or ["."]
    ruff = shutil.which("ruff")
    ruff_cmd = [ruff] if ruff else [*_python(), "ruff"]
    res.tools["ruff"] = tool_version([*ruff_cmd, "--version"])
    if not res.tools["ruff"]:
        _missing(res, "ruff", "ruff is not installed, so the lint check did not run.")
    else:
        argv = [*ruff_cmd, "check", "--isolated", "--output-format=json",
                f"--select={','.join(ruff_select)}", "--target-version=py311", *files]
        res.commands.append("ruff " + " ".join(argv[len(ruff_cmd):]))
        p = _run(argv, root)
        try:
            items = json.loads(p.stdout or "[]")
        except ValueError:
            items = []
            res.findings.append(Finding("ruff", "tool-error", "", 0, p.stderr.strip()[:500]))
        for it in items:
            loc = it.get("location") or {}
            res.findings.append(Finding("ruff", str(it.get("code") or "syntax"),
                                        _rel(it.get("filename", ""), root),
                                        int(loc.get("row", 0)), str(it.get("message", ""))))
    mypy_cmd = [*_python(), "mypy"]
    res.tools["mypy"] = tool_version([*mypy_cmd, "--version"])
    if not res.tools["mypy"]:
        _missing(res, "mypy", "mypy is not installed, so the type check did not run.")
    else:
        argv = [*mypy_cmd, "--strict", "--no-error-summary", "--show-error-codes",
                "--no-incremental", "--cache-dir", os.devnull, *files]
        res.commands.append("mypy " + " ".join(argv[len(mypy_cmd):]))
        p = _run(argv, root)
        for line in p.stdout.splitlines():
            m = re.match(r"^(.+?):(\d+)(?::\d+)?: error: (.*?)(?:\s+\[([\w-]+)\])?$", line)
            if m:
                res.findings.append(Finding("mypy", m.group(4) or "error", m.group(1),
                                            int(m.group(2)), m.group(3)))
    return res


def _rel(path: str, root: Path) -> str:
    try:
        return str(Path(path).resolve().relative_to(root.resolve()))
    except ValueError:
        return path


def _go_bin(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    gopath = os.environ.get("GOPATH") or str(Path.home() / "go")
    cand = Path(gopath) / "bin" / name
    return str(cand) if cand.exists() else None


_GO_LINE = re.compile(r"^(?:vet: )?(\S+?\.go):(\d+)(?::\d+)?: (.*)$")


def run_go(root: Path) -> StaticResult:
    res = StaticResult("go")
    go = shutil.which("go")
    res.tools["go vet"] = tool_version([go, "version"]) if go else ""
    if not go:
        _missing(res, "go vet", "go is not installed, so go vet did not run.")
    else:
        res.commands.append("go vet ./...")
        p = _run([go, "vet", "./..."], root)
        for line in (p.stderr + p.stdout).splitlines():
            m = _GO_LINE.match(line.strip())
            if m:
                res.findings.append(Finding("go vet", "vet", m.group(1), int(m.group(2)),
                                            m.group(3)))
        if p.returncode != 0 and not any(f.tool == "go vet" for f in res.findings):
            res.findings.append(Finding("go vet", "tool-error", "", 0,
                                        (p.stderr or p.stdout).strip()[:500]))
    sc = _go_bin("staticcheck")
    res.tools["staticcheck"] = tool_version([sc, "-version"]) if sc else ""
    if not sc:
        _missing(res, "staticcheck", "staticcheck is not installed (go install "
                 "honnef.co/go/tools/cmd/staticcheck@2025.1.1), so it did not run.")
    else:
        res.commands.append("staticcheck -f json -checks all ./...")
        p = _run([sc, "-f", "json", "-checks", "all", "./..."], root)
        for line in p.stdout.splitlines():
            try:
                it = json.loads(line)
            except ValueError:
                continue
            loc = it.get("location") or {}
            res.findings.append(Finding("staticcheck", str(it.get("code", "")),
                                        _rel(str(loc.get("file", "")), root),
                                        int(loc.get("line", 0)), str(it.get("message", ""))))
        if p.returncode not in (0, 1) or (p.returncode == 1 and not p.stdout.strip()):
            res.findings.append(Finding("staticcheck", "tool-error", "", 0,
                                        (p.stderr or p.stdout).strip()[:500]))
    return res


def run_rust(root: Path) -> StaticResult:
    res = StaticResult("rust")
    cargo = shutil.which("cargo")
    res.tools["clippy"] = tool_version([cargo, "clippy", "--version"]) if cargo else ""
    if not res.tools["clippy"]:
        _missing(res, "clippy", "cargo clippy is not installed, so it did not run.")
        return res
    argv = [str(cargo), "clippy", "--all-targets", "--message-format=json", "--",
            "-D", "warnings", "-W", "clippy::pedantic"]
    res.commands.append("cargo clippy --all-targets -- -D warnings -W clippy::pedantic")
    p = _run(argv, root)
    for line in p.stdout.splitlines():
        try:
            it = json.loads(line)
        except ValueError:
            continue
        if it.get("reason") != "compiler-message":
            continue
        msg = it.get("message") or {}
        if msg.get("level") not in ("warning", "error") or not msg.get("spans"):
            continue
        span = next((s for s in msg["spans"] if s.get("is_primary")), msg["spans"][0])
        code = (msg.get("code") or {}).get("code") or msg.get("level")
        res.findings.append(Finding("clippy", str(code), str(span.get("file_name", "")),
                                    int(span.get("line_start", 0)), str(msg.get("message"))))
    if p.returncode != 0 and not res.findings:
        res.findings.append(Finding("clippy", "tool-error", "", 0, p.stderr.strip()[-500:]))
    return dedupe_result(res)


_TSC_LINE = re.compile(r"^(.+?)\((\d+),\d+\): error (TS\d+): (.*)$")
_ESLINT_CONFIGS = ("eslint.config.js", "eslint.config.mjs", "eslint.config.cjs",
                   "eslint.config.ts", "eslint.config.mts")


# Pinned for the fallback through npx when the port has no local TypeScript or eslint.
NPX_TYPESCRIPT = ["typescript@5.6.3", "@types/node@22.10.2"]
NPX_ESLINT = "eslint@9.17.0"
# Core rules for plain JavaScript when the port has no eslint configuration of its own.
JS_RULES = ["no-unused-vars", "eqeqeq", "no-var", "prefer-const", "no-fallthrough",
            "no-unreachable", "no-dupe-keys", "no-self-compare", "no-constant-condition",
            "no-unsafe-finally", "no-loss-of-precision", "use-isnan", "valid-typeof",
            "no-cond-assign", "no-sparse-arrays", "no-shadow-restricted-names",
            "no-implicit-coercion", "no-throw-literal", "no-unused-expressions"]
_JS_SUFFIXES = (".ts", ".mts", ".cts", ".js", ".mjs", ".cjs")


def js_sources(root: Path) -> list[str]:
    """The port's JavaScript and TypeScript files, without dependencies or declarations."""
    out = []
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if any(part in ("node_modules", "dist", "build", ".git") for part in rel.parts):
            continue
        if p.is_file() and p.name.endswith(_JS_SUFFIXES) and not p.name.endswith(".d.ts"):
            out.append(rel.as_posix())
    return out


def _npx(packages: Sequence[str], tool: str) -> list[str]:
    npx = shutil.which("npx")
    if not npx:
        return []
    return [npx, "--yes", *[x for pkg in packages for x in ("-p", pkg)], tool]


def _typescript_kit() -> tuple[list[str], Path | None, tempfile.TemporaryDirectory[str] | None]:
    """A pinned TypeScript and Node type definitions, installed into a temporary folder
    with npm when the port has none of its own."""
    npm = shutil.which("npm")
    if not npm:
        return [], None, None
    tmp = tempfile.TemporaryDirectory(prefix="pgchangeling-tsc-")
    p = _run([npm, "install", "--no-audit", "--no-fund", "--silent", "--prefix", tmp.name,
              *NPX_TYPESCRIPT], Path(tmp.name))
    tsc = Path(tmp.name) / "node_modules" / ".bin" / "tsc"
    if p.returncode != 0 or not tsc.exists():
        tmp.cleanup()
        return [], None, None
    return [str(tsc)], Path(tmp.name) / "node_modules" / "@types", tmp


def run_typescript(root: Path) -> StaticResult:
    res = StaticResult("typescript")
    files = js_sources(root)
    local_tsc = root / "node_modules" / ".bin" / "tsc"
    kit: tempfile.TemporaryDirectory[str] | None = None
    types_root: Path | None = None
    if local_tsc.exists():
        tsc = [str(local_tsc)]
    else:
        tsc, types_root, kit = _typescript_kit()
    try:
        res.tools["tsc"] = tool_version([*tsc, "--version"]) if tsc else ""
        if not res.tools["tsc"]:
            _missing(res, "tsc", "TypeScript (tsc) is not installed in the port and npm "
                     "could not fetch it, so the type check did not run.")
        else:
            _tsc(res, root, tsc, files, types_root)
    finally:
        if kit is not None:
            kit.cleanup()
    _eslint(res, root, files)
    return dedupe_result(res)


def _tsc(res: StaticResult, root: Path, tsc: list[str], files: Sequence[str],
         types_root: Path | None) -> None:
    argv = [*tsc, "--noEmit", "--strict"]
    if (root / "tsconfig.json").exists():
        argv += ["-p", "tsconfig.json"]
    else:
        argv += ["--allowJs", "--checkJs", "--module", "nodenext", "--target", "es2022",
                 "--skipLibCheck"]
        if types_root is not None:
            argv += ["--typeRoots", str(types_root), "--types", "node"]
        argv += list(files)
    res.commands.append(" ".join(["tsc", *argv[len(tsc):]]).replace(
        str(types_root), "<pinned @types>"))
    p = _run(argv, root)
    for line in p.stdout.splitlines():
        m = _TSC_LINE.match(line.strip())
        if m:
            res.findings.append(Finding("tsc", m.group(3), m.group(1), int(m.group(2)),
                                        m.group(4)))
    if p.returncode != 0 and not any(f.tool == "tsc" for f in res.findings):
        res.findings.append(Finding("tsc", "tool-error", "", 0, p.stdout.strip()[:500]))


def _eslint(res: StaticResult, root: Path, files: Sequence[str]) -> None:
    local_eslint = root / "node_modules" / ".bin" / "eslint"
    has_config = any((root / c).exists() for c in _ESLINT_CONFIGS)
    typescript = any(f.endswith((".ts", ".mts", ".cts")) for f in files)
    if local_eslint.exists() and has_config:
        eslint, extra = [str(local_eslint)], ["."]
    elif not typescript:
        eslint = _npx([NPX_ESLINT], "eslint")
        extra = ["--no-config-lookup", *[x for r in JS_RULES for x in ("--rule", f"{r}: error")],
                 *files]
    else:
        eslint, extra = [], []
    res.tools["eslint"] = tool_version([*eslint, "--version"]) if eslint else ""
    if not res.tools["eslint"]:
        _missing(res, "eslint", "eslint is not set up for this TypeScript port (it needs "
                 "node_modules/.bin/eslint and an eslint.config file), so it did not run.")
        return
    argv = [*eslint, "--format", "json", "--max-warnings", "0", *extra]
    res.commands.append("eslint " + " ".join(argv[len(eslint):]))
    p = _run(argv, root)
    try:
        reports = json.loads(p.stdout or "[]")
    except ValueError:
        reports = []
        res.findings.append(Finding("eslint", "tool-error", "", 0, p.stderr.strip()[:500]))
    for f in reports:
        for msg in f.get("messages", []):
            res.findings.append(Finding("eslint", str(msg.get("ruleId") or "parse"),
                                        _rel(f.get("filePath", ""), root),
                                        int(msg.get("line", 0)), str(msg.get("message"))))


def dedupe(findings: Sequence[Finding]) -> list[Finding]:
    """One finding per (tool, rule, path, line, message): clippy reports a library's
    findings once per target it builds."""
    seen: set[tuple[str, str, str, int, str]] = set()
    out = []
    for f in findings:
        key = (f.tool, f.rule, f.path, f.line, f.message)
        if key not in seen:
            seen.add(key)
            out.append(f)
    return out


def dedupe_result(res: StaticResult) -> StaticResult:
    res.findings = dedupe(res.findings)
    return res


def apply_suppressions(findings: Sequence[Finding], rules: Sequence[Mapping[str, str]]
                       ) -> list[Finding]:
    """Mark findings suppressed by `rules` ({rule, path?, line?, reason}); a rule without a
    reason suppresses nothing."""
    for f in findings:
        for r in rules:
            reason = str(r.get("reason", "")).strip()
            if not reason or r.get("rule") != f.rule:
                continue
            if r.get("path") and r["path"] != f.path:
                continue
            if r.get("line") and int(r["line"]) != f.line:
                continue
            f.suppressed, f.reason = True, reason
            break
    return list(findings)


def run(language: str, root: Path, sources: Sequence[str] = ()) -> StaticResult:
    lang = language.lower()
    if lang == "python":
        return run_python(root, sources)
    if lang == "go":
        return run_go(root)
    if lang == "rust":
        return run_rust(root)
    if lang in ("typescript", "ts", "node", "javascript", "js"):
        return run_typescript(root)
    res = StaticResult(lang)
    res.findings.append(Finding("static", "unsupported-language", "", 0,
                                f"No strict static analysis is set up for {language!r}."))
    return res


__all__ = ["STRICT_RUFF", "Finding", "StaticResult", "apply_suppressions", "run",
           "dedupe", "js_sources", "run_go", "run_python", "run_rust", "run_typescript",
           "tool_version"]
