"""Mutation testing driven by tape replay, for a port in any language.

A tape that every port passes proves nothing. This checks the tapes can fail: it makes one
small change to the port's source at a time (a mutant), rebuilds, replays every tape, and
counts the mutants some call notices.

* A mutant whose build fails is **unviable** and left out of the score.
* A replay that stops answering within the per-call timeout is a **timeout**, counted on
  its own.
* Otherwise the mutant is **killed** when a call that matched on the unchanged port fails,
  and **survived** when none does. A survivor is either equivalent (the change does not
  alter behaviour) or a gap in the tapes; a person decides which.

Mutants are made on copies of the tree, never the original files. The operators are
deliberately few and the same in every language: relational flips (`<` and `<=`, `>` and
`>=`, `==` and `!=`), arithmetic (`+` and `-`, `*` and `/`), logical (`&&` and `||`,
`and` and `or`), boolean literals, integer literals plus and minus one, and removing a
unary `not` or `!`. A small lexer per language (Python, Go, Rust, TypeScript and
JavaScript) keeps comments and string literals out of it.
"""

from __future__ import annotations

import hashlib
import os
import random
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

TOOL = (__package__ or "changeling").rsplit(".", 1)[-1]

# --- lexing ---------------------------------------------------------------------------------

LANGS = {".py": "python", ".go": "go", ".rs": "rust", ".ts": "ts", ".tsx": "ts", ".mts": "ts",
         ".cts": "ts", ".js": "ts", ".mjs": "ts", ".cjs": "ts"}

_IDENT = re.compile(r"[A-Za-z0-9_]")
_PY_PREFIX = re.compile(r"(?i)(?:rb|br|fr|rf|r|b|f|u|t|tr|rt)?$")


def _skip_quoted(src: str, i: int, quote: str) -> int:
    """Index just past the closing `quote` of a string that opens at `i` (backslash
    escapes the next character)."""
    j = i + len(quote)
    n = len(src)
    while j < n:
        if src[j] == "\\":
            j += 2
            continue
        if src.startswith(quote, j):
            return j + len(quote)
        if len(quote) == 1 and src[j] == "\n" and quote != "`":
            return j  # an unterminated one-line string ends at the line
        j += 1
    return n


def _python_spans(src: str) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    i, n, start = 0, len(src), 0
    while i < n:
        c = src[i]
        if c == "#":
            out.append((start, i))
            j = src.find("\n", i)
            i = start = n if j < 0 else j
        elif c in "'\"":
            # A prefix such as rb or f belongs to the string.
            k = i
            while k > start and _IDENT.match(src[k - 1]):
                k -= 1
            word = src[k:i]
            begin = k if _PY_PREFIX.match(word) and word else i
            out.append((start, begin))
            quote = src[i:i + 3] if src[i:i + 3] in ("'''", '"""') else c
            i = start = _skip_quoted(src, i, quote)
        else:
            i += 1
    out.append((start, n))
    return out


def _c_like_spans(src: str, lang: str) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    i, n, start = 0, len(src), 0
    last = ""  # the last significant code character, to tell a regex from a division
    while i < n:
        c = src[i]
        two = src[i:i + 2]
        if two == "//":
            out.append((start, i))
            j = src.find("\n", i)
            i = start = n if j < 0 else j
        elif two == "/*":
            out.append((start, i))
            depth, j = 1, i + 2
            while j < n and depth:
                if src.startswith("/*", j) and lang == "rust":
                    depth, j = depth + 1, j + 2
                elif src.startswith("*/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            i = start = j
        elif c == '"' or (c == "`" and lang in ("go", "ts")) or (c == "'" and lang == "ts"):
            begin = i
            if lang == "rust" and i > 0 and src[i - 1] == "b":
                begin = i - 1
            out.append((start, begin))
            if c == "`" and lang == "go":
                j = src.find("`", i + 1)
                i = start = n if j < 0 else j + 1
            else:
                i = start = _skip_quoted(src, i, c)
            last = '"'
        elif lang == "rust" and c == "r" and re.match(r'r#*"', src[i:]) and (
                i == 0 or not _IDENT.match(src[i - 1]) or src[i - 1] == "b"):
            hashes = re.match(r"r(#*)\"", src[i:])
            assert hashes is not None
            close = '"' + hashes.group(1)
            begin = i - 1 if i > 0 and src[i - 1] == "b" else i
            out.append((start, begin))
            j = src.find(close, i + len(hashes.group(0)))
            i = start = n if j < 0 else j + len(close)
            last = '"'
        elif c == "'" and lang in ("go", "rust"):
            m = re.match(r"'(?:\\(?:u\{[0-9a-fA-F]+\}|x[0-9a-fA-F]{2}|[0-7]{1,3}|u[0-9a-fA-F]{4}"
                         r"|U[0-9a-fA-F]{8}|.)|[^'\\\n])'", src[i:])
            if m:  # a character literal; otherwise a Rust lifetime, which is code
                out.append((start, i))
                i = start = i + m.end()
                last = '"'
            else:
                i += 1
        elif c == "/" and lang == "ts" and (last in ("", "(", ",", "=", ":", "[", "!", "&", "|",
                                                     "?", "{", "}", ";", "+", "-", "*", "%",
                                                     "<", ">", "~", "^")
                                            or re.search(r"\b(return|typeof|case|in|of)\s*$",
                                                         src[start:i])):
            m = re.match(r"/(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+/[a-z]*", src[i:])
            if m:
                out.append((start, i))
                i = start = i + m.end()
                last = '"'
            else:
                i += 1
                last = "/"
        else:
            if not c.isspace():
                last = c
            i += 1
    out.append((start, n))
    return out


def code_spans(src: str, lang: str) -> list[tuple[int, int]]:
    """The [start, end) ranges of `src` that are code: no comments, no string literals."""
    spans = _python_spans(src) if lang == "python" else _c_like_spans(src, lang)
    return [(a, b) for a, b in spans if b > a]


# --- operators ------------------------------------------------------------------------------

# Longest first, so `<=` is read as one token and `<<` is never taken for two `<`.
_PUNCT = ["===", "!==", "<<=", ">>=", "**=", "//=", "...", "&&=", "||=", "??=",
          "==", "!=", "<=", ">=", "<<", ">>", "<-", "->", "=>", "&&", "||", "++", "--", "+=",
          "-=", "*=", "/=", "%=", "&=", "|=", "^=", "**", "//", "::", "..", ":=", "?.", "??",
          "<", ">", "+", "-", "*", "/", "!"]
_REL = {"<": "<=", "<=": "<", ">": ">=", ">=": ">", "==": "!=", "!=": "==",
        "===": "!==", "!==": "==="}
_ARITH = {"+": "-", "-": "+", "*": "/", "/": "*"}
_WORDS = {
    "python": {"and": ("logical", "or"), "or": ("logical", "and"),
               "True": ("boolean", "False"), "False": ("boolean", "True")},
    "go": {"true": ("boolean", "false"), "false": ("boolean", "true")},
    "rust": {"true": ("boolean", "false"), "false": ("boolean", "true")},
    "ts": {"true": ("boolean", "false"), "false": ("boolean", "true")},
}
_INT = re.compile(r"[0-9]+")
# An integer literal ends here: no letter, digit, "_" or decimal point follows (a range such
# as `0..n` is fine). Rust may add a type suffix, TypeScript a BigInt `n`.
_END = r"(?![A-Za-z0-9_])(?!\.(?!\.))"
_INT_SUFFIX = {"rust": re.compile(r"(?:[ui](?:8|16|32|64|128|size))?" + _END),
               "ts": re.compile(r"n?" + _END)}
_NO_SUFFIX = re.compile(_END)
_NUMBER_REST = re.compile(r"[0-9A-Za-z_]*(?:\.(?!\.)[0-9A-Za-z_]*)?")
OPERATORS = ("relational", "arithmetic", "logical", "boolean", "integer", "not")


@dataclass(frozen=True)
class Mutant:
    file: str  # relative to the root, with "/"
    offset: int
    line: int
    col: int
    original: str
    replacement: str
    operator: str

    @property
    def id(self) -> str:
        rep = self.replacement or "(removed)"
        return f"{self.file}:{self.line}:{self.col}:{self.original}->{rep}"

    @property
    def change(self) -> str:
        if not self.replacement:
            return f"removed {self.original.strip()!r}"
        return f"{self.original!r} -> {self.replacement!r}"


def _operand_before(code: str, i: int, after_literal: bool) -> bool:
    """True when the nearest code character before `i` ends an operand, so an operator at
    `i` is binary (not a unary sign, a pointer type or a dereference). `after_literal`: the
    code span starts right after a string literal, which is an operand too."""
    j = i - 1
    while j >= 0 and code[j] in " \t":
        j -= 1
    if j < 0:
        return after_literal
    return code[j].isalnum() or code[j] in "_)]"


def _line_col(src: str, offset: int) -> tuple[int, int]:
    line = src.count("\n", 0, offset) + 1
    return line, offset - (src.rfind("\n", 0, offset) + 1) + 1


def find_mutants(src: str, lang: str, file: str = "") -> list[Mutant]:
    """Every mutant of `src`, in source order."""
    found: list[tuple[int, str, str, str]] = []
    words = _WORDS[lang]
    for a, b in code_spans(src, lang):
        code = src[a:b]
        i = 0
        while i < len(code):
            c = code[i]
            if c.isalpha() or c == "_":
                m = re.match(r"[A-Za-z_][A-Za-z0-9_]*", code[i:])
                assert m is not None
                word = m.group(0)
                if word in words:
                    op, rep = words[word]
                    found.append((a + i, word, rep, op))
                elif lang == "python" and word == "not":
                    k = i + 3
                    while k < len(code) and code[k] in " \t":
                        k += 1
                    found.append((a + i, code[i:k], "", "not"))
                i += len(word)
                continue
            if c.isdigit():
                m = _INT.match(code, i)
                assert m is not None
                prev = code[i - 1] if i else ""
                tail = _INT_SUFFIX.get(lang, _NO_SUFFIX).match(code, m.end())
                lead_zero = len(m.group(0)) > 1 and m.group(0)[0] == "0"
                if prev != "." and tail and not lead_zero:
                    value = int(m.group(0))
                    found.append((a + i, m.group(0), str(value + 1), "integer"))
                    if value > 0:
                        found.append((a + i, m.group(0), str(value - 1), "integer"))
                rest = _NUMBER_REST.match(code, m.end())
                i = rest.end() if rest else m.end()
                continue
            tok = next((p for p in _PUNCT if code.startswith(p, i)), "")
            if not tok:
                i += 1
                continue
            if tok in _REL:
                if tok in ("<", ">") and not _operand_before(code, i, a > 0):
                    pass
                elif tok in ("<", ">") and lang in ("rust", "ts") and not (
                        code[i - 1:i].isspace() and code[i + 1:i + 2].isspace()):
                    pass  # `Vec<u8>`: formatted comparisons have a space on each side
                else:
                    found.append((a + i, tok, _REL[tok], "relational"))
            elif tok in _ARITH:
                spaced = (code[i - 1:i].isspace(), code[i + 1:i + 2].isspace())
                if tok == "*" and (spaced[0] != spaced[1] or lang == "go" and code[i - 1:i]
                                   == "]" and code[i + 1:i + 2].isalpha()):
                    pass  # `p *T`, `[]*T`: a pointer or a dereference, not a product
                elif _operand_before(code, i, a > 0) and code[i + 1:i + 2] != "=":
                    found.append((a + i, tok, _ARITH[tok], "arithmetic"))
            elif tok in ("&&", "||"):
                found.append((a + i, tok, "||" if tok == "&&" else "&&", "logical"))
            elif tok == "!" and lang != "python":
                prev = code[i - 1] if i else ""
                if not (prev and (prev.isalnum() or prev in "_)]#")):
                    found.append((a + i, tok, "", "not"))
            i += len(tok)
    out: list[Mutant] = []
    for off, orig, rep, op in found:
        line, col = _line_col(src, off)
        out.append(Mutant(file=file, offset=off, line=line, col=col, original=orig,
                          replacement=rep, operator=op))
    return out


def apply(src: str, m: Mutant) -> str:
    assert src[m.offset:m.offset + len(m.original)] == m.original, m.id
    return src[:m.offset] + m.replacement + src[m.offset + len(m.original):]


# --- running --------------------------------------------------------------------------------

@dataclass
class Outcome:
    mutant: Mutant
    status: str  # killed | survived | unviable | timeout | equivalent
    killed_by: list[str] = field(default_factory=list)  # tapes with a call that noticed
    calls_failed: dict[str, int] = field(default_factory=dict)
    seconds: float = 0.0
    detail: str = ""


@dataclass
class Plan:
    root: Path
    files: list[str]
    build: str | None
    replay: list[str]
    tapes: list[Path]
    timeout_s: float = 10.0
    build_timeout_s: float = 300.0
    link: list[str] = field(default_factory=list)
    ignore: list[str] = field(default_factory=lambda: [".git"])
    # A file the build writes (relative to the tree). A mutant whose build gives the same
    # bytes as the unchanged port's cannot behave differently: it is equivalent, it is not
    # replayed, and it is left out of the score (Trivial Compiler Equivalence).
    artifact: str | None = None


def _read(path: Path) -> str:
    """The file's text with its line endings as they are (Path.read_text has no newline
    argument before Python 3.13)."""
    with open(path, encoding="utf-8", newline="") as f:
        return f.read()


def _digest(plan: Plan, work: Path) -> str | None:
    if not plan.artifact:
        return None
    path = work / plan.artifact
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _shell(cmd: str, cwd: Path, timeout_s: float) -> tuple[bool, str]:
    """Run `cmd` through the shell; (succeeded, the tail of its output). A timeout kills the
    whole process group."""
    with subprocess.Popen(cmd, shell=True, cwd=cwd, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, errors="replace",
                          start_new_session=True) as proc:
        try:
            out, _ = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            return False, f"build took over {timeout_s:g}s"
    return proc.returncode == 0, (out or "")[-400:]


def _copy_tree(plan: Plan, dest: Path) -> None:
    links = set(plan.link)

    def ignore(d: str, names: list[str]) -> set[str]:
        rel = Path(d).relative_to(plan.root)
        skip = {n for n in names if n in plan.ignore}
        skip |= {n for n in names if (rel / n).as_posix() in links}
        return skip

    shutil.copytree(plan.root, dest, ignore=ignore, symlinks=True)
    for item in plan.link:
        src = plan.root / item
        if src.exists():
            (dest / item).parent.mkdir(parents=True, exist_ok=True)
            os.symlink(src.resolve(), dest / item)


class _Tapes:
    """Each tape, and which of its calls matched on the unchanged port."""

    def __init__(self, root: Path, paths: Sequence[Path]) -> None:
        from . import load_tape

        self.paths = list(paths)  # as given: relative to the root, or absolute
        self.calls = [load_tape(p if p.is_absolute() else root / p) for p in self.paths]
        self.baseline: list[list[bool]] = []


def _replay_all(plan: Plan, tapes: _Tapes, cwd: Path) -> tuple[list[list[bool]], bool]:
    """Per tape, which calls matched; and whether a call timed out."""
    from . import Adapter, replay

    out: list[list[bool]] = []
    timed_out = False
    for calls in tapes.calls:
        results = replay(calls, Adapter(plan.replay, cwd=cwd, timeout_s=plan.timeout_s))
        out.append([r.ok for r in results])
        timed_out |= any(r.kind == "crash" and r.detail.startswith("no answer within")
                         for r in results)
    return out, timed_out


def _judge_mutant(plan: Plan, tapes: _Tapes, work: Path, m: Mutant,
                  unchanged: str | None = None) -> Outcome:
    t0 = time.monotonic()
    path = work / m.file
    original = _read(path)
    try:
        path.write_text(apply(original, m), encoding="utf-8", newline="")
        if plan.build:
            ok, tail = _shell(plan.build, work, plan.build_timeout_s)
            if not ok:
                return Outcome(m, "unviable", seconds=time.monotonic() - t0,
                               detail=tail.strip().splitlines()[-1] if tail.strip() else "")
            if unchanged is not None and _digest(plan, work) == unchanged:
                return Outcome(m, "equivalent", seconds=time.monotonic() - t0,
                               detail="identical build output")
        oks, timed_out = _replay_all(plan, tapes, work)
    finally:
        path.write_text(original, encoding="utf-8", newline="")
    failed: dict[str, int] = {}
    for p, base, now in zip(tapes.paths, tapes.baseline, oks, strict=True):
        n = sum(1 for b, x in zip(base, now, strict=True) if b and not x)
        if n:
            failed[p.as_posix()] = n
    status = "timeout" if timed_out else "killed" if failed else "survived"
    return Outcome(m, status, killed_by=sorted(failed), calls_failed=failed,
                   seconds=time.monotonic() - t0)


def discover(plan: Plan) -> list[Mutant]:
    """Every mutant of the plan's files, in a fixed order: by file, then position."""
    out: list[Mutant] = []
    for rel in sorted(plan.files):
        lang = LANGS.get(Path(rel).suffix)
        if lang is None:
            raise ValueError(f"{rel}: no lexer for {Path(rel).suffix!r} files")
        src = _read(plan.root / rel)
        out.extend(find_mutants(src, lang, rel))
    return out


def choose(mutants: Sequence[Mutant], sample: int | None, seed: int) -> list[Mutant]:
    """`sample` mutants picked with `seed`, kept in discovery order; all when not sampling."""
    if sample is None or sample >= len(mutants):
        return list(mutants)
    picked = sorted(random.Random(seed).sample(range(len(mutants)), sample))
    return [mutants[i] for i in picked]


# A pool worker exits with this code when the run that started it has died.
ORPHANED = 86


def _watch_parent(ppid: int, *, getppid: Callable[[], int] = os.getppid,
                  interval: float = 2.0, sleep: Callable[[float], Any] = time.sleep,
                  die: Callable[[int], Any] = os._exit) -> None:
    """Return only after calling `die(ORPHANED)`, once the parent pid is no longer `ppid`
    (the worker was reparented to init or launchd because its parent died)."""
    while getppid() == ppid:
        sleep(interval)
    die(ORPHANED)


def _pool_init(start: Callable[..., None], *args: Any) -> None:
    """A pool worker's initializer: watch the parent from a daemon thread, so a killed run
    leaves no workers behind, then run the pool's own `start(*args)`. Polls with getppid,
    which works on macOS and Linux alike."""
    threading.Thread(target=_watch_parent, args=(os.getppid(),), daemon=True,
                     name="changeling-parent-watch").start()
    start(*args)


# One worker process's tree and tapes, set up once by `_start_worker`.
_WORKER: dict[str, Any] = {}


def _start_worker(plan: Plan, tmp: str, baseline: list[list[bool]], compare: bool) -> None:
    work = Path(tmp) / f"p{os.getpid()}"
    _copy_tree(plan, work)
    if plan.build:
        _shell(plan.build, work, plan.build_timeout_s)
    tapes = _Tapes(plan.root, plan.tapes)
    tapes.baseline = baseline
    # Each worker compares with its own build of the unchanged tree, so a path the build
    # writes into its output cannot make every mutant look different.
    _WORKER.update(plan=plan, tapes=tapes, work=work,
                   unchanged=_digest(plan, work) if compare else None)


def _in_worker(m: Mutant) -> Outcome:
    return _judge_mutant(_WORKER["plan"], _WORKER["tapes"], _WORKER["work"], m,
                         _WORKER["unchanged"])


def run(plan: Plan, *, sample: int | None = None, seed: int = 0, jobs: int = 1,
        operators: Iterable[str] = OPERATORS,
        progress: Callable[[Outcome], None] | None = None) -> dict[str, Any]:
    """Build and replay the unchanged port, then every chosen mutant. Returns the report.
    With `jobs` above one, mutants run in that many worker processes, each on its own copy
    of the tree; the report is the same as with one."""
    ops = set(operators)
    every = [m for m in discover(plan) if m.operator in ops]
    chosen = choose(every, sample, seed)
    tapes = _Tapes(plan.root, plan.tapes)
    jobs = max(1, min(jobs, len(chosen) or 1))
    outcomes: list[Outcome] = []
    with tempfile.TemporaryDirectory(prefix=f"{TOOL}-mutate-") as tmp:
        work = Path(tmp) / "base"
        _copy_tree(plan, work)
        if plan.build:
            ok, tail = _shell(plan.build, work, plan.build_timeout_s)
            if not ok:
                raise RuntimeError(f"the unchanged port does not build:\n{tail}")
        unchanged, equivalence = _reproducible(plan, work)
        baseline, timed_out = _replay_all(plan, tapes, work)
        if timed_out:
            raise RuntimeError("the unchanged port timed out on a tape")
        tapes.baseline = baseline
        if jobs == 1:
            results: Iterable[Outcome] = (_judge_mutant(plan, tapes, work, m, unchanged)
                                          for m in chosen)
            for o in results:
                outcomes.append(o)
                if progress:
                    progress(o)
        else:
            with ProcessPoolExecutor(max_workers=jobs, initializer=_pool_init,
                                     initargs=(_start_worker, plan, tmp, baseline,
                                               unchanged is not None)) as pool:
                for o in pool.map(_in_worker, chosen):
                    outcomes.append(o)
                    if progress:
                        progress(o)
    rep = report(plan, every, outcomes, baseline, sample=sample, seed=seed)
    rep["mutation"]["equivalence"] = equivalence
    return rep


def _reproducible(plan: Plan, work: Path) -> tuple[str | None, str]:
    """The unchanged build's digest, and how equivalence is judged: only when the unchanged
    port, built twice, gives the same bytes; otherwise off, and the report says why."""
    if not (plan.artifact and plan.build):
        return None, "off"
    first = _digest(plan, work)
    if first is None:
        return None, f"off: the build wrote no {plan.artifact}"
    ok, tail = _shell(plan.build, work, plan.build_timeout_s)
    if not ok:
        raise RuntimeError(f"the unchanged port does not build twice:\n{tail}")
    if _digest(plan, work) != first:
        return None, ("off: the unchanged port built twice gave different "
                      f"{plan.artifact} bytes")
    return first, "by identical build output"


def report(plan: Plan, every: Sequence[Mutant], outcomes: Sequence[Outcome],
           baseline: Sequence[Sequence[bool]], *, sample: int | None,
           seed: int) -> dict[str, Any]:
    count = {s: sum(1 for o in outcomes if o.status == s)
             for s in ("killed", "survived", "unviable", "timeout", "equivalent")}
    by_tape = {p.as_posix(): sum(1 for o in outcomes if p.as_posix() in o.killed_by)
               for p in plan.tapes}
    summary: dict[str, Any] = {
        "tool": f"{TOOL} mutate",
        "driven_by": "tape replay only",
        "mutants": len(outcomes),
        **count,
        "score": _score(count),
        "equivalence": "off",
        "by_tape": by_tape,
        "operators": sorted({m.operator for m in every}),
        "survivors": [{"where": f"{o.mutant.file}:{o.mutant.line}", "change": o.mutant.change,
                       "col": o.mutant.col}
                      for o in outcomes if o.status == "survived"],
    }
    if sample is not None and sample < len(every):
        summary["sampled"] = {"from": len(every), "taken": len(outcomes), "seed": seed}
    return {
        "mutation": summary,
        "baseline": {p.as_posix(): {"calls": len(b), "matched": sum(b)}
                     for p, b in zip(plan.tapes, baseline, strict=True)},
        "plan": {"files": sorted(plan.files), "build": plan.build,
                 "replay": shlex.join(plan.replay), "timeout_s": plan.timeout_s},
        "mutants": [{**{k: v for k, v in asdict(o.mutant).items() if k != "offset"},
                     "id": o.mutant.id, "status": o.status, "killed_by": o.killed_by,
                     "calls_failed": o.calls_failed, "seconds": round(o.seconds, 3),
                     **({"detail": o.detail} if o.detail else {})}
                    for o in outcomes],
    }


def _score(count: dict[str, int]) -> float | None:
    """Killed over the mutants that built and finished (timeouts and mutants equivalent by
    build output count as neither)."""
    judged = count["killed"] + count["survived"]
    return round(count["killed"] / judged, 4) if judged else None


__all__ = ["LANGS", "OPERATORS", "Mutant", "Outcome", "Plan", "apply", "choose", "code_spans",
           "discover", "find_mutants", "report", "run"]
