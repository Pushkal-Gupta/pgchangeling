"""Gray-box techniques: they use what is known about the package (its risks, its history,
its release artifact) to choose and judge cases.

* ``matrix``: each function's risk (likelihood times impact, each 1 to 3) sets how many cases
  it must get (``[depth]`` in the spec: low 5, medium 20, high 50 by default). Every case on
  every tape counts, and all of them must match.
* ``regression``: the files changed since the last release tag decide which functions are
  impacted; their calls on every tape are replayed first, then every tape in full.
* ``pattern``: cases per known bug class (Unicode, big integers, float rounding, regex engine
  differences, locale), for the classes the package's ``LOG.md`` mentions and the ones each
  param's type invites, plus the ``[[pattern]]`` cases in the spec.
* ``artifact``: build the real release artifact (a wheel, ``cargo package``, ``npm pack`` or
  a Go module zip), install it in a fresh temporary place, and replay every tape and run the
  README examples against the installed copy, never the source tree.
* ``security``: a dependency audit (pip-audit, cargo audit, npm audit, govulncheck), a
  catastrophic-backtracking probe (100 KB adversarial strings, 1 s each), a
  resource-exhaustion probe (10 MB inputs under a time and memory limit), and a scan of the
  artifact's files for secrets and files that should not ship.

``[artifact]`` keys in the spec: ``build`` (a shell command; ``{dist}`` is the output
folder), ``serve`` (argv that serves the installed port; a leading ``python`` means the
fresh environment's Python), ``prepare`` (a shell command run in the installed copy before
replay, such as a release build), and ``examples`` (false to skip README examples, with
``examples_why``). ``[security]`` keys: ``memory_mb`` (default 2048), ``big_timeout_s``
(default 60), ``allow`` (a list of ``{ path = "glob", why = "..." }`` for files the scan may
pass), and ``audit_why`` (why the dependency audit does not apply, for a port that is not a
package). When ``[not_applicable] artifact`` gives a reason, the content scan is skipped with
that reason; the backtracking and resource probes always run.
"""

from __future__ import annotations

import contextlib
import fnmatch
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pgchangeling import Call, Result, load_tape
from pgchangeling.qa.model import Metric, QAContext, TechniqueResult
from pgchangeling.qa.oracle import Case, compare, finish, load_groups, record, rel
from pgchangeling.qa.spec import Function, Spec, build_call
from pgchangeling.runner import scrubbed_env

MATCH_BAR = ("every generated case runs on the original and the port gives the same answer")


def all_tapes(ctx: QAContext) -> list[Path]:
    """Every tape: the technique tapes under ``shadow/qa`` and any suite tapes in
    ``shadow``."""
    found = sorted(ctx.tape_dir.glob("*.jsonl")) if ctx.tape_dir.exists() else []
    shadow = ctx.root / "shadow"
    if shadow.exists():
        found += sorted(shadow.glob("*.jsonl"))
    return found


def _sh(cmd: str | Sequence[str], cwd: Path, timeout: float = 600.0,
        env: dict[str, str] | None = None) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, cwd=cwd, shell=isinstance(cmd, str), capture_output=True,
                           text=True, timeout=timeout, env=env)
    except FileNotFoundError as exc:
        return 127, str(exc)
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout:g}s"
    return p.returncode, (p.stdout + p.stderr)[-2000:]


def tool_version(argv: Sequence[str]) -> str:
    code, out = _sh(list(argv), Path.cwd(), timeout=120)
    if code != 0:
        return ""
    line = out.strip().splitlines()[0] if out.strip() else ""
    return line.strip()


# --- matrix --------------------------------------------------------------------------------

def replay_all(ctx: QAContext) -> dict[str, list[Result]]:
    out: dict[str, list[Result]] = {}
    for tape in all_tapes(ctx):
        res = compare(load_tape(tape), ctx, load_groups(tape))
        out[rel(ctx, tape)] = res or []
    return out


def matrix(spec: Spec, ctx: QAContext,
           replayed: dict[str, list[Result]] | None = None) -> TechniqueResult:
    if not ctx.port_cmd:
        return TechniqueResult(id="matrix", family="gray", ok=False,
                               notes="no port command was given; depth cannot be judged")
    replayed = replayed if replayed is not None else replay_all(ctx)
    have: dict[str, int] = {}
    good: dict[str, int] = {}
    for results in replayed.values():
        for r in results:
            have[r.call.fn] = have.get(r.call.fn, 0) + 1
            good[r.call.fn] = good.get(r.call.fn, 0) + int(r.ok)
    rows: list[str] = []
    met = 0
    for fn in spec.functions:
        level = fn.risk.level
        need = getattr(spec.depth, level)
        h, g = have.get(fn.target, 0), good.get(fn.target, 0)
        fine = h >= need and g == h
        met += int(fine)
        rows.append(f"{fn.target} risk {fn.risk.likelihood}x{fn.risk.impact}={fn.risk.score} "
                    f"{level}: needs {need}, has {h}, {g} match" + ("" if fine else " (SHORT)"))
    n = len(spec.functions)
    return TechniqueResult(
        id="matrix", family="gray", side="both", cases=n, passed=met,
        metric=Metric(name="functions at the depth their risk requires", hit=met, total=n),
        bar="each function has at least the cases its risk level requires "
            f"(low {spec.depth.low}, medium {spec.depth.medium}, high {spec.depth.high}), and "
            "every one of them matches",
        ok=n > 0 and met == n, notes="\n".join(rows))


# --- regression ----------------------------------------------------------------------------

def _git(root: Path, *args: str) -> tuple[int, str]:
    return _sh(["git", "-C", str(root), *args], root, timeout=60)


def changed_since_release(spec: Spec, root: Path) -> tuple[str, list[str] | None, str]:
    """(tag, files changed since it relative to ``root``, note). Files is None when there is
    no git history to compare with."""
    code, top = _git(root, "rev-parse", "--show-toplevel")
    if code != 0:
        return "", None, "not a git repository"
    top_path = Path(top.strip())
    tag = spec.package.release_tag
    if not tag:
        code, out = _git(root, "describe", "--tags", "--abbrev=0")
        tag = out.strip() if code == 0 else ""
    if not tag:
        return "", None, "no release tag yet"
    code, out = _git(root, "diff", "--name-only", tag, "--", ".")
    if code != 0:
        return tag, None, f"git diff against {tag} failed: {out.strip()[:200]}"
    _, untracked = _git(root, "ls-files", "--others", "--exclude-standard", "--full-name",
                        "--", ".")
    files: list[str] = []
    for name in [*out.split("\n"), *untracked.split("\n")]:
        name = name.strip()
        if not name:
            continue
        full = top_path / name
        try:
            files.append(full.resolve().relative_to(root.resolve()).as_posix())
        except ValueError:
            continue
    return tag, sorted(set(files)), ""


def impacted(spec: Spec, changed: Sequence[str] | None) -> list[str]:
    if changed is None:
        return list(spec.targets)
    ch = set(changed)
    pkg_port = set(spec.package.port_src)
    out: list[str] = []
    for fn in spec.functions:
        mine = set(fn.port_src) or pkg_port
        if fn.source in ch or mine & ch or "qa/spec.toml" in ch:
            out.append(fn.target)
    return out


def _subset(calls: Sequence[Call], groups: Sequence[tuple[int, int]],
            fns: set[str]) -> tuple[list[Call], list[tuple[int, int]]]:
    """The calls to ``fns``, keeping whole any sequence that touches one of them."""
    keep: list[Call] = []
    out_groups: list[tuple[int, int]] = []
    grouped: set[int] = set()
    for a, b in groups:
        grouped.update(range(a, b))
        if any(calls[i].fn in fns for i in range(a, b)):
            out_groups.append((len(keep), len(keep) + b - a))
            keep.extend(calls[a:b])
    loose = [c for i, c in enumerate(calls) if i not in grouped and c.fn in fns]
    shift = len(loose)
    return loose + keep, [(a + shift, b + shift) for a, b in out_groups]


def regression(spec: Spec, ctx: QAContext) -> tuple[TechniqueResult, dict[str, list[Result]]]:
    tag, changed, why = changed_since_release(spec, ctx.root)
    hit = impacted(spec, changed)
    notes = [f"since {tag}: {len(changed)} file(s) changed" if changed is not None
             else f"{why}: every function counts as impacted"]
    notes.append("impacted: " + (", ".join(hit) or "none"))
    tapes = all_tapes(ctx)
    if not ctx.port_cmd:
        return TechniqueResult(id="regression", family="gray", ok=False,
                               notes="\n".join([*notes, "no port command was given"])), {}
    first_total = first_ok = 0
    for tape in tapes:
        calls, groups = _subset(load_tape(tape), load_groups(tape), set(hit))
        if calls:
            res = compare(calls, ctx, groups) or []
            first_total += len(res)
            first_ok += sum(r.ok for r in res)
    notes.append(f"impacted first: {first_ok} of {first_total} call(s) match")
    replayed = replay_all(ctx)
    total = sum(len(v) for v in replayed.values())
    ok_n = sum(r.ok for v in replayed.values() for r in v)
    for name, res in replayed.items():
        bad = [r for r in res if not r.ok]
        if bad:
            notes.append(f"{name}: {len(bad)} mismatch(es), first {bad[0].call.fn} "
                         f"{bad[0].kind} {bad[0].detail}".rstrip())
    notes.append(f"then everything: {ok_n} of {total} call(s) on {len(tapes)} tape(s) match")
    return TechniqueResult(
        id="regression", family="gray", side="both", cases=total, passed=ok_n,
        tape="shadow/qa/*.jsonl",
        metric=Metric(name="calls matching on every tape", hit=ok_n, total=total),
        bar="the impacted functions' calls replay first, then every tape replays, and every "
            "call matches",
        ok=total > 0 and ok_n == total and first_ok == first_total,
        notes="\n".join(notes)), replayed


# --- pattern -------------------------------------------------------------------------------

BUILTIN_PATTERNS: dict[str, dict[str, list[Any]]] = {
    "unicode": {"str": ["é", "é", "İstanbul", "straße", "\U0001d11e",
                        "a​b", "x y", "﻿bom", "٠١٢",
                        "שלום abc", "Ä", "ＡＢ",
                        "ǅungla"]},
    "bigint": {"int": [2**53, 2**53 + 1, -(2**53) - 1, 2**63 - 1, 2**63, -(2**63),
                       -(2**63) - 1, 2**64, 10**30],
               "float": [2**53 + 1, 2**63]},
    "float": {"float": [0.1, 0.2, 0.1 + 0.2, 1e-7, 1e21, 0.5, 1.5, 2.5, -2.5, 1.005,
                        123456789.123456789, 5e-324, 1.7976931348623157e308, -0.0, 1e16]},
    "regex": {"str": ["a\n", "line1\nline2", "$", "^", ".*", "a.b", "١٢",
                      " x ", "\t\v\f", "wordé", "a\r\nb", "x y",
                      "a\u0085b", "(a|b)"]},
    "locale": {"str": ["İ", "ı", "i", "I", "ß", "STRASSE", "ǅ",
                       "1,5", "1.000,5", "ΟΔΟΣ", "ẞ",
                       "Ångström"]},
}

LOG_KEYWORDS: dict[str, re.Pattern[str]] = {
    "unicode": re.compile(r"unicode|utf-?8|surrogate|combining|normali[sz]|nf[ck]?[cd]\b|"
                          r"grapheme|code ?point", re.I),
    "bigint": re.compile(r"big ?int|large int|2\*\*53|2\*\*63|overflow|i64|u64|int64|"
                         r"arbitrary precision", re.I),
    "float": re.compile(r"float|rounding|round\(|precision|decimal|ulp|nan\b|infinit", re.I),
    "regex": re.compile(r"regex|regexp|regular expression|backtrack|\\d|\\w|\\s", re.I),
    "locale": re.compile(r"locale|turkish|casefold|upper ?case|lower ?case|collat", re.I),
}


def classes_from_log(path: Path) -> dict[str, list[str]]:
    """Bug classes the defect log mentions, with the lines that mention them."""
    if not path.exists():
        return {}
    out: dict[str, list[str]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        for cls, rx in LOG_KEYWORDS.items():
            if rx.search(line):
                out.setdefault(cls, []).append(line.strip()[:120])
    return out


def _default_classes(fn: Function) -> set[str]:
    types = {p.type for p in fn.params}
    out: set[str] = set()
    if "str" in types:
        out |= {"unicode", "regex", "locale"}
    if "int" in types:
        out.add("bigint")
    if "float" in types:
        out |= {"float", "bigint"}
    return out


def gen_pattern(spec: Spec) -> tuple[list[Case], list[str]]:
    history = classes_from_log(spec.root / spec.package.log)
    notes = [f"{cls} from {spec.package.log}: {lines[0]!r}" for cls, lines in history.items()]
    out: list[Case] = []
    for fn in spec.functions:
        wanted = set(fn.patterns) if fn.patterns is not None else _default_classes(fn)
        wanted |= set(history) & (_default_classes(fn) | wanted)
        for cls in sorted(wanted):
            by_type = BUILTIN_PATTERNS.get(cls, {})
            for p in fn.params:
                for v in by_type.get(p.type, []):
                    args, kwargs = build_call(fn, {p.name: v})
                    out.append(Case(fn=fn.target, args=args, kwargs=kwargs,
                                    label=f"{cls}: {p.name}={json.dumps(v)[:30]}"))
    for pat in spec.patterns:
        for s in pat.cases:
            out.append(Case(fn=s.fn, args=s.args, kwargs=s.kwargs, expect=s.expect,
                            label=f"pattern {pat.name!r} ({pat.cls or 'history'})"))
    return out, notes


def pattern(spec: Spec, ctx: QAContext) -> TechniqueResult:
    cases, notes = gen_pattern(spec)
    rec = record(spec, cases, time_limit_s=ctx.time_limit_s * 10)
    results = compare(rec.calls, ctx, rec.groups)
    return finish("pattern", ctx, rec, results, bar=MATCH_BAR, notes=notes,
                  generated=len(cases))


# --- artifact ------------------------------------------------------------------------------

@dataclass
class Installed:
    ok: bool
    artifact: Path | None = None
    sdist: Path | None = None  # a Python source distribution, scanned with the artifact
    cmd: list[str] = field(default_factory=list)
    cwd: Path | None = None
    python: Path | None = None
    log: list[str] = field(default_factory=list)


def _env_python(env: Path) -> Path:
    return env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _serve_cmd(spec: Spec, python: Path | None) -> list[str]:
    serve = spec.artifact.get("serve") or spec.package.port_cmd
    argv = [str(x) for x in serve]
    if python is not None and argv and argv[0] in ("python", "python3"):
        argv[0] = str(python)
    return argv


def _one(dist: Path, pattern_: str) -> Path | None:
    found = sorted(dist.glob(pattern_))
    return found[-1] if found else None


def _module_zip(root: Path, dest: Path) -> tuple[Path | None, str]:
    """A Go module zip as the proxy would serve it: every file git tracks under the module
    root, minus vendor/ and nested modules, under ``<module>@<version>/``."""
    gomod = root / "go.mod"
    if not gomod.exists():
        return None, "no go.mod"
    m = re.search(r"^module\s+(\S+)", gomod.read_text(encoding="utf-8"), re.M)
    if not m:
        return None, "go.mod names no module"
    module = m.group(1)
    code, out = _git(root, "ls-files", "--cached", "--others", "--exclude-standard")
    files = [f for f in out.split("\n") if f.strip()] if code == 0 else [
        p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()]
    nested = {Path(f).parent.as_posix() for f in files
              if f.endswith("go.mod") and f != "go.mod"}
    keep = [f for f in files if not f.startswith("vendor/")
            and not any(f.startswith(n + "/") for n in nested)]
    version = "v0.0.0-qa"
    name = f"{module.replace('/', '_')}@{version}.zip"
    dest.mkdir(parents=True, exist_ok=True)
    out_zip = dest / name
    with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED) as z:
        for f in keep:
            if (root / f).is_file():
                z.write(root / f, f"{module}@{version}/{f}")
    return out_zip, ""


def build_and_install(spec: Spec, ctx: QAContext, work: Path) -> Installed:
    """Build the release artifact into ``work/dist`` and install it under ``work``."""
    lang = spec.package.language
    root = ctx.root
    dist = work / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    inst = Installed(ok=False)
    custom = spec.artifact.get("build")
    if lang == "python":
        cmd = custom or 'uv build --out-dir "{dist}" .'
        code, out = _sh(cmd.replace("{dist}", str(dist)), root)
        inst.log.append(f"build: {cmd} -> exit {code}")
        inst.artifact = _one(dist, "*.whl")
        inst.sdist = _one(dist, "*.tar.gz")
        if code or inst.artifact is None:
            inst.log.append(out[-600:])
            return inst
        env = work / "env"
        code, out = _sh(["uv", "venv", "--quiet", "--python", sys.executable, str(env)], work)
        py = _env_python(env)
        if code == 0:
            code, out = _sh(["uv", "pip", "install", "--quiet", "--python", str(py),
                             str(inst.artifact)], work)
        inst.log.append(f"install into a fresh environment -> exit {code}")
        if code:
            inst.log.append(out[-600:])
            return inst
        inst.python = py
        run_dir = work / "run"
        run_dir.mkdir(exist_ok=True)
        inst.cwd, inst.cmd = run_dir, _serve_cmd(spec, py)
    elif lang == "node":
        cmd = custom or 'npm pack --silent --pack-destination "{dist}"'
        code, out = _sh(cmd.replace("{dist}", str(dist)), root)
        inst.log.append(f"build: {cmd} -> exit {code}")
        inst.artifact = _one(dist, "*.tgz")
        if code or inst.artifact is None:
            inst.log.append(out[-600:])
            return inst
        run_dir = work / "run"
        run_dir.mkdir(exist_ok=True)
        (run_dir / "package.json").write_text('{"name": "qa-artifact-check", "private": true}\n',
                                              encoding="utf-8")
        code, out = _sh(["npm", "install", "--silent", "--no-audit", "--no-fund",
                         str(inst.artifact)], run_dir)
        inst.log.append(f"npm install of the tarball -> exit {code}")
        if code:
            inst.log.append(out[-600:])
            return inst
        inst.cwd, inst.cmd = run_dir, _serve_cmd(spec, None)
    elif lang == "rust":
        cmd = custom or ('cargo package --quiet --allow-dirty --no-verify '
                         '--target-dir "{work}/target"')
        code, out = _sh(cmd.replace("{dist}", str(dist)).replace("{work}", str(work)), root)
        inst.log.append(f"build: {cmd} -> exit {code}")
        crate = _one(work / "target" / "package", "*.crate") or _one(dist, "*.crate")
        inst.artifact = crate
        if code or crate is None:
            inst.log.append(out[-600:])
            return inst
        run_dir = work / "run"
        with tarfile.open(crate, "r:gz") as t:
            t.extractall(run_dir, filter="data")
        inner = next(p for p in run_dir.iterdir() if p.is_dir())
        inst.cwd, inst.cmd = inner, _serve_cmd(spec, None)
    elif lang == "go":
        z, why = _module_zip(root, dist)
        inst.log.append("build: Go module zip from the files git tracks" if z else why)
        inst.artifact = z
        if z is None:
            return inst
        run_dir = work / "run"
        with zipfile.ZipFile(z) as zz:
            zz.extractall(run_dir)
        inner = min((p.parent for p in run_dir.rglob("go.mod")), key=lambda p: len(p.parts))
        inst.cwd, inst.cmd = inner, _serve_cmd(spec, None)
    prep = spec.artifact.get("prepare")
    if prep and inst.cwd is not None:
        code, out = _sh(str(prep), inst.cwd, timeout=900)
        inst.log.append(f"prepare: {prep} -> exit {code}")
        if code:
            inst.log.append(out[-600:])
            return inst
    inst.ok = bool(inst.cmd)
    if not inst.cmd:
        inst.log.append("no serve command: set [artifact] serve or [package] port_cmd")
    return inst


_FENCE = re.compile(r"^```[ \t]*([A-Za-z0-9_+-]*)[^\n]*\n(.*?)^```", re.M | re.S)
_LANG_FENCES = {"python": ("python", "py", "python3"),
                "node": ("js", "javascript", "mjs", "ts", "typescript", "mts")}
_TS_FENCES = ("ts", "typescript", "mts")
# A statement followed by a comment that is a JavaScript value: `compare("1", "2"); // -1`.
_RESULT_COMMENT = re.compile(
    r"^(?P<indent>[ \t]*)(?!(?:import|export|const|let|var|return|function|class|if|for|while)"
    r"\b)(?P<expr>\S[^;]*?);[ \t]*//[ \t]*(?P<want>(?:-?[0-9]|\"|'|`|\{|\[|true\b|false\b|"
    r"null\b|undefined\b|NaN\b|-?Infinity\b).*?)[ \t]*$", re.M)


def _readme_blocks(spec: Spec, ctx: QAContext) -> list[tuple[str, str]]:
    path = ctx.root / spec.package.readme
    if not path.exists():
        return []
    tags = _LANG_FENCES.get(spec.package.language, ())
    out = []
    for m in _FENCE.finditer(path.read_text(encoding="utf-8")):
        lang, body = m.group(1).lower(), m.group(2)
        if lang in tags and "qa: skip" not in body.split("\n", 1)[0]:
            out.append((lang, body))
    return out


def readme_examples(spec: Spec, ctx: QAContext) -> list[str]:
    """Code blocks in the README that the installed package can run: fenced in the
    package's language (for node, JavaScript or TypeScript) and not marked with
    ``qa: skip`` on their first line."""
    return [body for _, body in _readme_blocks(spec, ctx)]


def check_result_comments(body: str) -> tuple[str, int]:
    """A JavaScript or TypeScript example with each ``expr; // value`` line turned into an
    assertion that ``expr`` deep-equals ``value`` (node:assert/strict), and how many. A
    comment that is prose, not a value, is left alone."""
    n = 0

    def sub(m: re.Match[str]) -> str:
        nonlocal n
        n += 1
        return (f"{m['indent']}__qa_assert.deepStrictEqual(({m['expr']}), ({m['want']}), "
                f"{json.dumps(m['expr'] + ' // ' + m['want'])});")

    out = _RESULT_COMMENT.sub(sub, body)
    return out, n


def run_examples(spec: Spec, ctx: QAContext, inst: Installed) -> tuple[int, int, list[str]]:
    """(passed, total, notes) for the README examples against the installed copy."""
    lang = spec.package.language
    if spec.artifact.get("examples") is False:
        why = spec.artifact.get("examples_why", "")
        return 0, 0, [f"README examples skipped by the spec: {why}" if why else
                      "README examples skipped by the spec without a reason"]
    assert inst.cwd is not None
    notes: list[str] = []
    if lang in ("python", "node"):
        blocks = _readme_blocks(spec, ctx)
        passed = 0
        for i, (fence, body) in enumerate(blocks):
            if lang == "python":
                assert inst.python is not None
                f = inst.cwd / f"readme_example_{i}.py"
                f.write_text(body, encoding="utf-8")
                code, out = _sh([str(inst.python), "-I", str(f)], inst.cwd, timeout=120)
            else:
                # TypeScript runs with Node's type stripping (Node 22.6 or later); each
                # `expr; // value` line is checked, so the README's stated results are tested.
                module = fence in _TS_FENCES or "import " in body
                checked, n_checks = check_result_comments(body)
                head = ('import __qa_assert from "node:assert/strict";\n' if module else
                        'const __qa_assert = require("node:assert/strict");\n')
                ext = ("mts" if fence in _TS_FENCES else "mjs") if module else "cjs"
                f = inst.cwd / f"readme_example_{i}.{ext}"
                f.write_text(head + checked, encoding="utf-8")
                argv = ["node", *(["--experimental-strip-types"] if ext == "mts" else []),
                        str(f)]
                code, out = _sh(argv, inst.cwd, timeout=120)
                notes.append(f"README example {i}: {n_checks} stated result(s) checked")
            if code == 0:
                passed += 1
            else:
                notes.append(f"README example {i} failed: {out.strip()[-200:]}")
        if not blocks:
            notes.append(f"no {lang} examples in {spec.package.readme}")
        return passed, len(blocks), notes
    if lang == "rust":
        code, out = _sh(["cargo", "test", "--doc", "--quiet"], inst.cwd, timeout=900)
        notes.append(f"cargo test --doc in the packaged crate -> exit {code}")
        if code:
            notes.append(out.strip()[-300:])
        return int(code == 0), 1, notes
    code, out = _sh(["go", "test", "-run", "^Example", "./..."], inst.cwd, timeout=900)
    notes.append(f"go test -run ^Example in the module zip -> exit {code}")
    if code:
        notes.append(out.strip()[-300:])
    return int(code == 0), 1, notes


def artifact(spec: Spec, ctx: QAContext, work: Path) -> tuple[TechniqueResult, Installed]:
    inst = build_and_install(spec, ctx, work)
    notes = list(inst.log)
    bar = ("the release artifact builds, installs in a fresh environment, and the installed "
           "copy passes every tape and README example")
    if not inst.ok:
        return TechniqueResult(id="artifact", family="gray", side="artifact", bar=bar,
                               ok=False, notes="\n".join(notes)), inst
    total = passed = 0
    for tape in all_tapes(ctx):
        res = compare(load_tape(tape), ctx, load_groups(tape), cmd=inst.cmd,
                      cwd=inst.cwd) or []
        total += len(res)
        passed += sum(r.ok for r in res)
        bad = [r for r in res if not r.ok]
        if bad:
            notes.append(f"{rel(ctx, tape)}: {len(bad)} mismatch(es) on the installed copy, "
                         f"first {bad[0].kind} {bad[0].detail}".rstrip())
    notes.append(f"tapes on the installed copy: {passed} of {total} call(s) match")
    ex_ok, ex_n, ex_notes = run_examples(spec, ctx, inst)
    notes += ex_notes
    notes.append(f"README examples: {ex_ok} of {ex_n} pass")
    ok = total > 0 and passed == total and ex_ok == ex_n
    if spec.artifact.get("examples") is False and not spec.artifact.get("examples_why"):
        ok = False
    return TechniqueResult(
        id="artifact", family="gray", side="artifact", cases=total + ex_n,
        passed=passed + ex_ok, tape="shadow/qa/*.jsonl",
        metric=Metric(name="tape calls and examples passing on the installed artifact",
                      hit=passed + ex_ok, total=total + ex_n),
        bar=bar, ok=ok, notes="\n".join(notes)), inst


# --- security ------------------------------------------------------------------------------

STARTUP_TIMEOUT_S = 120.0


class PortSession:
    """The port as a process answering one timed request at a time. A request that does
    not answer in time kills the process; the next request starts a new one. Peak memory
    of each process comes from ``os.wait4`` when it exits."""

    def __init__(self, argv: Sequence[str], cwd: Path) -> None:
        self.argv, self.cwd = list(argv), cwd
        self.proc: subprocess.Popen[str] | None = None
        self.lines: queue.Queue[str | None] = queue.Queue()
        self.peak_bytes = 0

    def _start(self) -> subprocess.Popen[str]:
        proc = subprocess.Popen(self.argv, cwd=self.cwd, env=scrubbed_env(),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, bufsize=1)
        self.lines = queue.Queue()
        lines = self.lines

        def pump() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                lines.put_nowait(line)
            lines.put_nowait(None)

        threading.Thread(target=pump, daemon=True).start()
        return proc

    def _warm_up(self) -> bool:
        """Send one request for a function no port has and wait for its answer, so a timed
        request does not also pay for the port's start-up (a Python port importing its
        libraries can take over a second on a busy machine)."""
        assert self.proc is not None and self.proc.stdin is not None
        try:
            self.proc.stdin.write(json.dumps({"fn": "pgchangeling_qa:warm_up", "args": [],
                                              "kwargs": {}}) + "\n")
            self.proc.stdin.flush()
            return self.lines.get(timeout=STARTUP_TIMEOUT_S) is not None
        except queue.Empty:
            return True  # the timed request then finds the port silent, as it is
        except (BrokenPipeError, OSError):
            return False

    def call(self, request: dict[str, Any], timeout: float) -> tuple[str, float, Any]:
        """(status, seconds, answer): status is ok, timeout, crash or protocol. The port's
        start-up is not part of the time."""
        if self.proc is None:
            self.proc = self._start()
            if not self._warm_up():
                # A port that exits on a function it does not know breaks the protocol
                # (it should answer unsupported); start it again, and its start-up is then
                # part of the first timed request.
                self.close()
                self.proc = self._start()
        assert self.proc.stdin is not None
        start = time.perf_counter()
        try:
            self.proc.stdin.write(json.dumps(request) + "\n")
            self.proc.stdin.flush()
            line = self.lines.get(timeout=timeout)
        except queue.Empty:
            elapsed = time.perf_counter() - start
            self.close(kill=True)
            return "timeout", elapsed, None
        except (BrokenPipeError, OSError):
            line = None
        elapsed = time.perf_counter() - start
        if line is None:
            self.close(kill=True)
            return "crash", elapsed, None
        try:
            return "ok", elapsed, json.loads(line)
        except ValueError:
            return "protocol", elapsed, None

    def close(self, kill: bool = False) -> None:
        proc, self.proc = self.proc, None
        if proc is None:
            return
        if kill and proc.poll() is None:
            proc.kill()
        else:
            if proc.stdin:
                with contextlib.suppress(OSError):
                    proc.stdin.close()
        self.peak_bytes = max(self.peak_bytes, _reap(proc, 10.0))


def _reap(proc: subprocess.Popen[Any], timeout: float) -> int:
    """Wait for ``proc`` and return its peak resident memory in bytes (0 if unknown)."""
    deadline = time.monotonic() + timeout
    if not hasattr(os, "wait4"):
        proc.wait()
        return 0
    while True:
        try:
            pid, status, ru = os.wait4(proc.pid, os.WNOHANG)
        except ChildProcessError:  # already reaped by Popen.poll(): no usage to read
            return 0
        if pid:
            proc.returncode = os.waitstatus_to_exitcode(status)
            scale = 1 if sys.platform == "darwin" else 1024
            return int(ru.ru_maxrss) * scale
        if time.monotonic() > deadline:
            proc.kill()
            deadline = time.monotonic() + 5
        time.sleep(0.01)


def probe_original(spec: Spec, case: Case, timeout: float) -> tuple[str, float, int]:
    """(status, seconds, 0) for one call on the original in its own process. The original
    is timed for comparison only; its memory is not judged."""
    path = str((spec.root / spec.package.original_path).resolve())
    req = json.dumps({"path": path, "fn": case.fn, "args": case.args, "kwargs": case.kwargs})
    proc = subprocess.Popen([sys.executable, "-m", f"{__package__}._probe"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True)
    start = time.perf_counter()
    try:
        out, _ = proc.communicate(req, timeout=timeout)
        status = "ok" if proc.returncode == 0 and out.strip() else "crash"
        elapsed = json.loads(out)["elapsed"] if status == "ok" else (
            time.perf_counter() - start)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        return "timeout", time.perf_counter() - start, 0
    return status, float(elapsed), 0


ADVERSARIAL_SIZE = 100_000


def adversarial_strings(n: int = ADVERSARIAL_SIZE) -> dict[str, str]:
    """Inputs that make backtracking regex engines blow up, each ``n`` characters long."""
    return {
        "a then !": "a" * (n - 1) + "!",
        "spaces then x": " " * (n - 1) + "x",
        "a-space pairs": ("a " * (n // 2))[:n - 1] + "!",
        "tabs and newlines": ("\t\n" * (n // 2))[:n],
        "dashes": "-" * (n - 1) + "@",
        "digits then x": "1" * (n - 1) + "x",
        "dots": "." * (n - 1) + "a",
        "nested words": ("ab" * (n // 2))[:n - 1] + "é",
    }


def _big_value(ptype: str) -> Any:
    if ptype == "str":
        return ("lorem ipsum " * 900_000)[:10_000_000]
    if ptype == "list":
        return [1] * 3_000_000
    if ptype == "dict":
        return {f"k{i}": i for i in range(600_000)}
    if ptype == "int":
        return 10**4000  # Python's JSON stops at 4300 digits; the largest it reads
    return None


def audit_dependencies(spec: Spec, ctx: QAContext, inst: Installed | None,
                       work: Path) -> tuple[bool, list[str], dict[str, str]]:
    """(clean, notes, tool versions) for the dependency audit of the package's language."""
    lang = spec.package.language
    tools: dict[str, str] = {}
    root = ctx.root
    if lang == "python":
        if inst is None or inst.python is None:
            return False, ["dependency audit needs the installed artifact, which is missing"], {}
        code, out = _sh(["uv", "pip", "freeze", "--python", str(inst.python)], work)
        own = re.sub(r"[-_.]+", "-", spec.package.name).lower()
        reqs = [ln for ln in out.splitlines() if ln.strip() and "==" in ln
                and re.sub(r"[-_.]+", "-", ln.split("==")[0]).lower() != own]
        cmd = (["pip-audit"] if shutil.which("pip-audit") else
               ["uvx", "--from", "pip-audit==2.9.0", "pip-audit"] if ctx.install_tools
               and shutil.which("uvx") else [])
        if cmd:
            v = tool_version([*cmd, "--version"])
            if v:
                tools["pip-audit"] = v.split()[-1]
        if not reqs:
            return True, ["no third-party runtime dependencies in the installed artifact, so "
                          "there is nothing to audit"], tools
        if not cmd or "pip-audit" not in tools:
            return False, ["pip-audit is not installed (run with --install-tools to fetch it "
                           "from PyPI)"], tools
        req = work / "requirements-audit.txt"
        req.write_text("\n".join(reqs) + "\n", encoding="utf-8")
        code, out = _sh([*cmd, "-r", str(req), "--no-deps", "--disable-pip",
                         "--progress-spinner", "off"], work, timeout=600)
        return code == 0, [f"pip-audit on {len(reqs)} dependency(ies) -> exit {code}",
                           *([out.strip()[-300:]] if code else [])], tools
    if lang == "rust":
        if not shutil.which("cargo-audit") and ctx.install_tools:
            _sh(["cargo", "install", "cargo-audit", "--locked"], root, timeout=1800)
        v = tool_version(["cargo", "audit", "--version"])
        if not v:
            return False, ["cargo audit is not installed (run with --install-tools to fetch "
                           "it from crates.io)"], tools
        tools["cargo-audit"] = v.split()[-1]
        if not (root / "Cargo.lock").exists():
            _sh(["cargo", "generate-lockfile"], root)
        code, out = _sh(["cargo", "audit", "--quiet"], root, timeout=600)
        return code == 0, [f"cargo audit -> exit {code}",
                           *([out.strip()[-300:]] if code else [])], tools
    if lang == "node":
        v = tool_version(["npm", "--version"])
        if not v:
            return False, ["npm is not installed"], tools
        tools["npm"] = v
        # The package's manifest: at the repository root, or else (a package in a
        # subfolder) the one the installed artifact carries, audited where it was installed.
        manifest = root / "package.json"
        where = root
        if not manifest.exists() and inst is not None and inst.cwd is not None:
            manifest = inst.cwd / "node_modules" / spec.package.name / "package.json"
            where = inst.cwd
        if not manifest.exists():
            return False, ["no package.json at the root and no installed artifact to read "
                           "one from"], tools
        pkg = json.loads(manifest.read_text(encoding="utf-8"))
        if not pkg.get("dependencies"):
            name = ("package.json" if where == root else
                    "the installed package's package.json")
            return True, [f"no runtime dependencies in {name}, so there is nothing to "
                          "audit"], tools
        if not (where / "package-lock.json").exists():
            _sh(["npm", "install", "--package-lock-only", "--silent"], where)
        code, out = _sh(["npm", "audit", "--omit=dev"], where, timeout=600)
        return code == 0, [f"npm audit --omit=dev -> exit {code}",
                           *([out.strip()[-300:]] if code else [])], tools
    gv = shutil.which("govulncheck")
    if not gv and ctx.install_tools:
        _sh(["go", "install", "golang.org/x/vuln/cmd/govulncheck@v1.1.4"], root, timeout=1800)
        gopath = _sh(["go", "env", "GOPATH"], root)[1].strip()
        cand = Path(gopath) / "bin" / "govulncheck"
        gv = str(cand) if cand.exists() else None
    if not gv:
        return False, ["govulncheck is not installed (run with --install-tools to fetch it "
                       "with go install)"], tools
    tools["govulncheck"] = tool_version([gv, "-version"]) or "unknown"
    code, out = _sh([gv, "./..."], root, timeout=900)
    return code == 0, [f"govulncheck ./... -> exit {code}",
                       *([out.strip()[-300:]] if code else [])], tools


SECRET_PATTERNS: dict[str, re.Pattern[str]] = {
    "AWS access key": re.compile(r"AKIA[0-9A-Z]{16}"),
    "private key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "GitHub token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36}\b|github_pat_[A-Za-z0-9_]{50,}"),
    "Slack token": re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    "API key": re.compile(r"\bsk-[A-Za-z0-9_-]{32,}\b|AIza[0-9A-Za-z_-]{35}"),
    "personal path": re.compile(r"/Users/[A-Za-z][^/\s\"']*/|/home/[A-Za-z][^/\s\"']*/"),
}
STRAY_GLOBS = (".env", "*.env", "*.pem", "*.key", "id_rsa*", "id_ed25519*", ".DS_Store",
               "*.pyc", "*/__pycache__/*", "*/.git/*", ".git/*", "*.log", "*/.venv/*",
               "*.sqlite", "*.sqlite3", "*.db", "*/.idea/*", "*/.vscode/*", "*.orig",
               "*.rej", "*~", "*.swp", "*/node_modules/*", "*.npmrc", "*.pypirc",
               "*credentials*", "*.p12", "*.keystore")


def artifact_members(path: Path) -> list[tuple[str, bytes]]:
    out: list[tuple[str, bytes]] = []
    if path.suffix in (".whl", ".zip"):
        with zipfile.ZipFile(path) as z:
            for info in z.infolist():
                if not info.is_dir():
                    out.append((info.filename, z.read(info) if info.file_size < 4_000_000
                                else b""))
    else:
        with tarfile.open(path, "r:*") as t:
            for m in t.getmembers():
                if m.isfile():
                    f = t.extractfile(m)
                    out.append((m.name, f.read() if f and m.size < 4_000_000 else b""))
    return out


def scan_contents(path: Path, allow: Sequence[dict[str, str]] = ()) -> list[str]:
    """Findings in a built artifact: files that should not ship and text that looks secret."""
    findings: list[str] = []
    for name, data in artifact_members(path):
        if any(fnmatch.fnmatch(name, a.get("path", "")) and a.get("why") for a in allow):
            continue
        base = name.rsplit("/", 1)[-1]
        for g in STRAY_GLOBS:
            if fnmatch.fnmatch(name, g) or fnmatch.fnmatch(base, g):
                findings.append(f"stray file {name} (matches {g})")
                break
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        for what, rx in SECRET_PATTERNS.items():
            m = rx.search(text)
            if m:
                findings.append(f"{what} in {name}")
    return findings


def scan_package(inst: Installed, allow: Sequence[dict[str, str]] = ()) -> list[str]:
    """Findings in everything that ships: the artifact and, for Python, the sdist too."""
    found = scan_contents(inst.artifact, allow) if inst.artifact is not None else []
    if inst.sdist is not None:
        found += [f"{f} ({inst.sdist.name})" for f in scan_contents(inst.sdist, allow)]
    return found


def security(spec: Spec, ctx: QAContext, inst: Installed | None,
             work: Path) -> tuple[TechniqueResult, dict[str, str]]:
    notes: list[str] = []
    checks: dict[str, bool] = {}
    sec = spec.security
    no_artifact = spec.not_applicable.get("artifact", "")
    tools: dict[str, str] = {}
    if sec.get("audit_why"):
        notes.append(f"dependency audit not run: {sec['audit_why']}")
    else:
        clean, dep_notes, tools = audit_dependencies(spec, ctx, inst, work)
        checks["dependency audit"] = clean
        notes += dep_notes
    cmd = inst.cmd if inst and inst.ok else ctx.port_cmd
    cwd = inst.cwd if inst and inst.ok and inst.cwd else ctx.root
    mem_limit = int(sec.get("memory_mb", 2048)) * 1024 * 1024
    big_timeout = float(sec.get("big_timeout_s", 60))
    limit = ctx.time_limit_s
    redos_n = redos_bad = 0
    big_n = big_bad = 0
    if not cmd:
        checks["port probes"] = False
        notes.append("no port command, so the port was not probed")
    else:
        session = PortSession(cmd, cwd)
        try:
            for fn in spec.functions:
                for p in fn.params:
                    if p.type != "str":
                        continue
                    for label, s in adversarial_strings().items():
                        args, kwargs = build_call(fn, {p.name: s})
                        case = Case(fn=fn.target, args=args, kwargs=kwargs)
                        redos_n += 1
                        status, secs, _ = session.call(case.request(), timeout=limit + 4)
                        ostatus, osecs, _ = probe_original(spec, case, limit + 4)
                        if status in ("timeout", "crash", "protocol") or secs > limit:
                            redos_bad += 1
                            notes.append(f"port: {fn.target} {p.name}={label} (100 KB): "
                                         f"{status} in {secs:.2f}s")
                        if ostatus == "timeout" or osecs > limit:
                            notes.append(f"original also slow: {fn.target} {p.name}={label}: "
                                         f"{ostatus} in {osecs:.2f}s (reported, not a port "
                                         f"failure)")
        finally:
            session.close()
        for fn in spec.functions:
            for p in fn.params:
                big = _big_value(p.type)
                if big is None:
                    continue
                args, kwargs = build_call(fn, {p.name: big})
                req = {"fn": fn.target, "args": args, "kwargs": kwargs}
                one = PortSession(cmd, cwd)
                big_n += 1
                status, secs, _ = one.call(req, timeout=big_timeout)
                one.close(kill=status != "ok")
                peak = one.peak_bytes
                if status != "ok" or peak > mem_limit:
                    big_bad += 1
                    notes.append(f"port: {fn.target} {p.name} at about 10 MB: {status} in "
                                 f"{secs:.1f}s, peak {peak // 2**20} MiB")
                else:
                    notes.append(f"{fn.target} {p.name} at about 10 MB: answered in "
                                 f"{secs:.1f}s, peak {peak // 2**20} MiB")
        checks["regex backtracking"] = redos_bad == 0
        checks["resource exhaustion"] = big_bad == 0
        notes.append(f"backtracking probe: {redos_n - redos_bad} of {redos_n} adversarial "
                     f"100 KB input(s) answered within {limit:g}s")
    if inst is not None and inst.artifact is not None:
        found = scan_package(inst, sec.get("allow", []))
        checks["package contents"] = not found
        names = " and ".join(p.name for p in (inst.artifact, inst.sdist) if p is not None)
        notes.append(f"scanned {names}: " +
                     ("; ".join(found[:10]) if found else "no secrets or stray files"))
    elif no_artifact:
        notes.append(f"package contents not scanned: {no_artifact}")
    else:
        checks["package contents"] = False
        notes.append("no artifact was built, so its contents were not scanned")
    passed = sum(checks.values())
    failed = [k for k, v in checks.items() if not v]
    if failed:
        notes.insert(0, "failed: " + ", ".join(failed))
    return TechniqueResult(
        id="security", family="gray", side="both", cases=len(checks) + redos_n + big_n,
        passed=passed + (redos_n - redos_bad) + (big_n - big_bad),
        metric=Metric(name="security checks passed", hit=passed, total=len(checks)),
        bar="no known vulnerable dependency, no input taking over 1 s on a 100 KB adversarial "
            "string, no crash or hang on a 10 MB input within the time and memory limits, no "
            "secret or stray file in the package",
        ok=not failed, notes="\n".join(notes)), tools


__all__ = ["BUILTIN_PATTERNS", "Installed", "PortSession", "adversarial_strings",
           "all_tapes", "artifact", "artifact_members", "audit_dependencies",
           "build_and_install", "changed_since_release", "classes_from_log", "gen_pattern",
           "impacted", "matrix", "pattern", "readme_examples", "regression", "replay_all",
           "scan_contents", "scan_package", "security", "tool_version"]
