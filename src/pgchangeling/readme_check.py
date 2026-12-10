"""The README check: claims a port's README makes, compared with what was measured.

A README is where a person reads what a port is worth, and the audit of 10 December found
lines in them that had stopped being true: a call total from before the last tapes, a
mutation count from an earlier run, a limitation the adapter no longer has. Each check
below reads one kind of claim and compares it with `shadow/verification.json`, the tapes,
the package's own version and, when given, the API coverage report:

* **version**: an install line (`cargo add`, `go get`, `npm install`, `pip install`) names
  the version in Cargo.toml, package.json, pyproject.toml or the newest `vX.Y.Z` tag;
* **tapes**: each row of a tape table gives the tape's calls and matched calls, and a
  total ("replaying N calls") is the sum of the manifest's tapes or of the table's;
* **python**: the reference Python of the manifest is named, and a sentence about
  recording names no other;
* **unicode**: "Python 3.N ... Unicode V" pairs agree with that Python's Unicode version,
  and when the tapes hold non-ASCII text the README names the reference's version;
* **mutation**: the last mutation figures (a table with Killed and Survived columns, or a
  sentence "N killed, N survived") match the manifest's mutation block, and "N mutants
  survive that ..." matches the survivors that are not claimed equivalent;
* **names**: a name the README calls not ported is not one the port has, every public
  callable the port lacks is named as not ported, and the generated API coverage line is
  in the README as generated;
* **branches**: with branch coverage in the manifest, the README carries the generated
  line with both figures (the measured modules, and ported code), every missed branch in
  ported code has a verdict, and nothing declared not ported is a name the API report says
  the port has;
* **unsupported**: "answers `unsupported` for a float, list or dict" is false when the
  tapes hold such arguments and every call matches.

Each finding carries the README line it is about. An empty list means the README is clean.
"""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import Call, load_tape
from . import branches as br

# The Unicode version of each Python's unicodedata module.
UNICODE = {"3.8": "12.1", "3.9": "13.0", "3.10": "13.0", "3.11": "14.0", "3.12": "15.0",
           "3.13": "15.1", "3.14": "16.0"}


@dataclass
class Finding:
    check: str
    line: int  # 1-based; 0 when the README as a whole lacks something
    text: str
    problem: str

    def as_dict(self) -> dict[str, Any]:
        return {"check": self.check, "line": self.line, "text": self.text,
                "problem": self.problem}


def _num(s: str) -> int:
    return int(s.replace(",", ""))


def _clip(s: str, n: int = 160) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[:n - 3] + "..."


# --- the package's own version ---------------------------------------------------------------

def package_version(root: Path) -> str | None:
    """The version the port's own files give: Cargo.toml, package.json, pyproject.toml (in
    the root or one level down), else the newest vX.Y.Z git tag."""
    for path in [root, *sorted(p for p in root.iterdir() if p.is_dir()
                               and not p.name.startswith(".")
                               and p.name not in ("node_modules", "target"))]:
        cargo, pkg, py = path / "Cargo.toml", path / "package.json", path / "pyproject.toml"
        if cargo.is_file():
            v = tomllib.loads(cargo.read_text(encoding="utf-8")).get("package", {}).get("version")
            if isinstance(v, str):
                return v
        if pkg.is_file():
            v = json.loads(pkg.read_text(encoding="utf-8")).get("version")
            if isinstance(v, str):
                return v
        if py.is_file():
            v = tomllib.loads(py.read_text(encoding="utf-8")).get("project", {}).get("version")
            if isinstance(v, str):
                return v
    try:
        tags = subprocess.run(["git", "-C", str(root), "tag", "--list", "v*"],
                              capture_output=True, text=True, timeout=30, check=False).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    found = [t.strip() for t in tags.splitlines() if re.fullmatch(r"v\d+\.\d+\.\d+", t.strip())]
    if not found:
        return None
    best = max(found, key=lambda t: tuple(int(x) for x in t[1:].split(".")))
    return best[1:]


_INSTALL = re.compile(r"(?:cargo add|go get|npm (?:install|i)|pnpm add|yarn add|pip install)"
                      r"\s+([^\s`]+)")


def check_version(lines: Sequence[str], version: str | None, names: Iterable[str]
                  ) -> list[Finding]:
    """Install lines for the port itself (a name in `names`) that pin another version."""
    if version is None:
        return []
    own = [n for n in names if n]
    out = []
    for i, line in enumerate(lines, 1):
        for m in _INSTALL.finditer(line):
            pin = re.match(r"(.+?)(?:@|==)v?([\w.+-]+)$", m.group(1))
            if not pin or not any(n in pin.group(1) for n in own):
                continue
            pinned = pin.group(2)
            if pinned != version:
                out.append(Finding("version", i, _clip(line), f"installs {pinned}; the "
                                   f"package is at {version}"))
    return out


# --- tapes and totals ------------------------------------------------------------------------

def _tables(lines: Sequence[str]) -> list[tuple[int, list[str], list[tuple[int, list[str]]]]]:
    """Markdown tables: (header line number, header cells, [(line number, cells)])."""
    out = []
    i = 0
    while i < len(lines):
        if (lines[i].lstrip().startswith("|") and i + 1 < len(lines)
                and re.match(r"^\s*\|?\s*:?-{3,}", lines[i + 1])):
            head = _cells(lines[i])
            rows = []
            j = i + 2
            while j < len(lines) and lines[j].lstrip().startswith("|"):
                rows.append((j + 1, _cells(lines[j])))
                j += 1
            out.append((i + 1, head, rows))
            i = j
        else:
            i += 1
    return out


def _cells(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def _col(head: Sequence[str], *names: str) -> int | None:
    for k, h in enumerate(head):
        low = h.lower()
        if any(low == n or low.startswith(n) for n in names):
            return k
    return None


def check_tapes(lines: Sequence[str], manifest: Mapping[str, Any], root: Path
                ) -> list[Finding]:
    tapes = {t["file"]: t for t in manifest.get("tapes", []) if isinstance(t, dict)}
    out: list[Finding] = []
    table_sums: list[int] = []
    for _, head, rows in _tables(lines):
        ci, mi = _col(head, "calls"), _col(head, "match")
        if ci is None or _col(head, "tape") is None:
            continue
        total = 0
        for n, cells in rows:
            m = re.search(r"`([^`]+\.jsonl)`", cells[0]) if cells else None
            num = re.fullmatch(r"[\d,]+", cells[ci]) if ci < len(cells) else None
            if not m or not num:
                continue
            calls = _num(num.group(0))
            total += calls
            file = m.group(1)
            want = tapes.get(file, {}).get("calls")
            if want is None and "*" not in file and (root / file).is_file():
                want = len(load_tape(root / file))
            if want is not None and want != calls:
                out.append(Finding("tapes", n, _clip(lines[n - 1]),
                                   f"{file} has {want:,} calls; the README says {calls:,}"))
            if mi is not None and mi < len(cells) and file in tapes:
                mm = re.match(r"([\d,]+) of ([\d,]+)", cells[mi])
                t = tapes[file]
                if mm and "matched" in t and (_num(mm.group(1)), _num(mm.group(2))) != (
                        t["matched"], t["calls"]):
                    out.append(Finding("tapes", n, _clip(lines[n - 1]),
                                       f"{file}: {t['matched']:,} of {t['calls']:,} match; "
                                       f"the README says {mm.group(0)}"))
        if total:
            table_sums.append(total)
    sums = {sum(t.get("calls", 0) for t in tapes.values()), *table_sums}
    for i, line in enumerate(lines, 1):
        for m in re.finditer(r"\b(?:replaying|replays|replayed)\s+([\d,]{2,})\s+calls"
                             r"(?=\s+recorded)", line):
            n = _num(m.group(1))
            if n not in sums:
                out.append(Finding("tapes", i, _clip(line),
                                   f"{n:,} calls; the tapes hold "
                                   + " or ".join(f"{s:,}" for s in sorted(sums))))
    return out


# --- Python and Unicode ----------------------------------------------------------------------

def _sentences(lines: Sequence[str]) -> list[tuple[int, str]]:
    """Sentences with the line each starts on; prose only (code blocks skipped)."""
    out: list[tuple[int, str]] = []
    buf, start, fence = "", 0, False
    for i, line in enumerate(lines, 1):
        if line.strip().startswith("```"):
            fence = not fence
            continue
        if fence:
            continue
        if not line.strip() or line.lstrip().startswith(("- ", "* ", "|", "#")):
            if buf:
                out += _split(buf, start)
            buf, start = "", 0
            if not line.strip():
                continue
        if not buf:
            start = i
        buf += " " + line.strip()
    if buf:
        out += _split(buf, start)
    return out


def _split(text: str, line: int) -> list[tuple[int, str]]:
    return [(line, s) for s in re.split(r"(?<=[.;])\s+(?=[A-Z(`])", text.strip()) if s]


def check_python(lines: Sequence[str], manifest: Mapping[str, Any]) -> list[Finding]:
    ref = str((manifest.get("upstream") or {}).get("python") or "")
    if not ref:
        return []
    text = "\n".join(lines)
    out = []
    if ref not in text:
        out.append(Finding("python", 0, "", f"the reference Python {ref} (the manifest's) is "
                                            "not named"))
    for n, s in _sentences(lines):
        if not re.search(r"\brecord", s, re.I) or ref in s:
            continue
        for m in re.finditer(r"Python (3\.\d+\.\d+)", s):
            if m.group(1) != ref:
                out.append(Finding("python", n, _clip(s), f"names Python {m.group(1)} for "
                                   f"recording; the manifest's reference is {ref}"))
    return out


def _non_ascii_text(calls: Iterable[Call]) -> bool:
    def walk(v: Any, depth: int = 0) -> bool:
        if isinstance(v, str):
            return any(ord(c) > 127 for c in v)
        if depth < 4 and isinstance(v, list):
            return any(walk(x, depth + 1) for x in v)
        if depth < 4 and isinstance(v, dict):
            return any(walk(x, depth + 1) for x in v.values())
        return False
    return any(walk(c.args) or walk(c.kwargs) for c in calls)


def _uv(v: str) -> str:
    """A Unicode version without trailing zero parts: 15.0.0 and 15 are the same."""
    parts = v.split(".")
    while len(parts) > 1 and parts[-1] == "0":
        parts.pop()
    return ".".join(parts)


def check_unicode(lines: Sequence[str], manifest: Mapping[str, Any],
                  calls: Sequence[Call]) -> list[Finding]:
    out = []
    for n, s in _sentences(lines):
        for m in re.finditer(r"Python (3\.\d+)(?:\.\d+)?(?P<gap>[^.;]{0,50}?)"
                             r"Unicode(?: database is| version)? (\d+(?:\.\d+)?)", s):
            if re.search(r"Rust|Node|ICU|Go |Python|Unicode", m.group("gap")):
                continue
            want = UNICODE.get(m.group(1))
            got = m.group(3)
            if want and _uv(got) != _uv(want):
                out.append(Finding("unicode", n, _clip(s), f"Python {m.group(1)} has Unicode "
                                   f"{want}; the README says {got}"))
    ref = str((manifest.get("upstream") or {}).get("python") or "")
    want = UNICODE.get(".".join(ref.split(".")[:2]))
    if want and _non_ascii_text(calls):
        text = " ".join(" ".join(lines).split())
        alts = "|".join(re.escape(v) for v in {want, _uv(want)})
        if not re.search(rf"Unicode(?: database is| version)? (?:{alts})(?!\d|\.[1-9])",
                         text):
            out.append(Finding("unicode", 0, "", f"the tapes hold non-ASCII text, but the "
                                                 f"README does not name Unicode {want}, the "
                                                 f"version of its reference Python {ref}"))
    return out


# --- mutation ----------------------------------------------------------------------------------

_PROSE = {"killed": r"([\d,]+) killed", "survived": r"([\d,]+) survived",
          "unviable": r"([\d,]+) unviable", "timeout": r"([\d,]+) timed out",
          "equivalent": r"([\d,]+) equivalent", "mutants": r"\(([\d,]+) mutants",
          "score": r"score is ([\d.]+)%"}


def _latest_mutation(lines: Sequence[str]) -> tuple[int, dict[str, float]] | None:
    """The README's last mutation figures, from a table row or a sentence, by position."""
    found: list[tuple[int, dict[str, float]]] = []
    for _, head, rows in _tables(lines):
        if _col(head, "killed") is None or _col(head, "survived") is None or not rows:
            continue
        n, cells = rows[-1]
        cols = {"mutants": _col(head, "mutants"), "killed": _col(head, "killed"),
                "survived": _col(head, "survived"), "unviable": _col(head, "unviable"),
                "timeout": _col(head, "timed out", "timeout"),
                "equivalent": _col(head, "equivalent"), "score": _col(head, "score")}
        got: dict[str, float] = {}
        for key, k in cols.items():
            if k is None or k >= len(cells):
                continue
            m = re.fullmatch(r"([\d,]+(?:\.\d+)?)%?", cells[k])
            if m:
                got[key] = float(m.group(1).replace(",", ""))
            if key == "mutants" and "in " in head[k].lower():
                got["mutants_from"] = got.pop("mutants", 0.0)
        found.append((n, got))
    for n, s in _sentences(lines):
        if not re.search(_PROSE["killed"], s) or not re.search(_PROSE["survived"], s):
            continue
        got = {}
        for key, pat in _PROSE.items():
            m = re.search(pat, s)
            if m:
                got[key] = float(m.group(1).replace(",", ""))
        found.append((n, got))
    return max(found, key=lambda f: f[0]) if found else None


def check_mutation(lines: Sequence[str], manifest: Mapping[str, Any]) -> list[Finding]:
    mut = manifest.get("mutation")
    if not isinstance(mut, Mapping):
        return []
    out = []
    latest = _latest_mutation(lines)
    if latest is not None:
        n, got = latest
        want: dict[str, float] = {k: float(mut[k]) for k in
                                  ("mutants", "killed", "survived", "unviable", "timeout",
                                   "equivalent") if isinstance(mut.get(k), int)}
        if isinstance(mut.get("score"), int | float):
            want["score"] = round(float(mut["score"]) * 100, 1)
        sampled = mut.get("sampled")
        if isinstance(sampled, Mapping) and "from" in sampled:
            want["mutants_from"] = float(sampled["from"])
        diff = [f"{k} {got[k]:g} (the manifest: {want[k]:g})" for k in got
                if k in want and abs(got[k] - want[k]) > (0.05 if k == "score" else 0)]
        if diff:
            out.append(Finding("mutation", n, _clip(lines[n - 1]),
                               "the README's last mutation figures disagree: "
                               + ", ".join(diff)))
    survivors = mut.get("survivors") or []
    not_eq = sum(1 for s in survivors
                 if not str(s.get("why", "")).strip().lower().startswith("equivalent"))
    for i, line in enumerate(lines, 1):
        for m in re.finditer(r"([\d,]+) (?:mutants? )?survive(?:s)? that", line):
            k = _num(m.group(1))
            if k != not_eq:
                out.append(Finding("mutation", i, _clip(line),
                                   f"says {k} survive that a call could kill; the manifest "
                                   f"has {not_eq} survivors not marked equivalent"))
    return out


# --- names -----------------------------------------------------------------------------------

# A line that declares names missing from the port.
_NOT_PORTED = re.compile(r"not ported|not port\b|left out|leaves out|out of scope|"
                         r"not included|omitted|omits|is missing|are missing|lacks|"
                         r"not implemented|no port of|not in the port|does not have|"
                         r"was not ported|were not ported|isn't ported|aren't ported", re.I)
# Narrower, for "named as not ported": only words that say so of the names beside them.
_SAYS_NOT_PORTED = re.compile(r"not ported|left out of the port|out of scope|"
                              r"not in the port|no port of|isn't ported|aren't ported", re.I)


def _blocks(lines: Sequence[str]) -> list[tuple[int, str]]:
    """Paragraphs and list items with their first line."""
    out: list[tuple[int, str]] = []
    buf, start = "", 0
    for i, line in enumerate(lines, 1):
        new = not line.strip() or line.lstrip().startswith(("- ", "* ", "#", "|"))
        if new and buf:
            out.append((start, buf))
            buf = ""
        if not line.strip():
            continue
        if not buf:
            start = i
        buf += " " + line.strip()
        if line.lstrip().startswith("|"):
            out.append((start, buf))
            buf = ""
    if buf:
        out.append((start, buf))
    return out


def check_names(lines: Sequence[str], api: Mapping[str, Any]) -> list[Finding]:
    rows = api.get("names", [])
    by_name = {r["name"]: r for r in rows}
    out = []
    blocks = _blocks(lines)
    declared = [(n, b) for n, b in blocks if _NOT_PORTED.search(b)]
    for n, b in _sentences(lines):
        if not _SAYS_NOT_PORTED.search(b):
            continue
        for m in re.finditer(r"`([A-Za-z_][\w.]*)`", b):
            r = by_name.get(m.group(1))
            if r is not None and r["status"] == "ported" and r.get("via") == "port":
                out.append(Finding("names", n, _clip(b), f"`{m.group(1)}` is named as not "
                                   f"ported, but the port has it ({r.get('port', '')})"))
    for r in rows:
        if r["status"] != "missing" or r["kind"] == "constant":
            continue
        name = r["name"]
        short = name.split(".")[-1]
        cls = name.split(".")[0] if "." in name else None
        pats = [re.escape(name)]
        if cls is None or not short.startswith("__"):
            pats.append(r"(?<![\w.])" + re.escape(short) + r"(?!\w)")
        rx = re.compile("|".join(pats))
        if not any(rx.search(b) for _, b in declared):
            out.append(Finding("names", 0, "", f"`{name}` is not ported, and no line says so"))
    for name in api.get("api", {}).get("adapter_logic_flags", []):
        rx = re.compile(r"(?<![\w.])" + re.escape(name) + r"(?!\w)")
        if not any(rx.search(b) and re.search(r"\badapter\b", b, re.I) for _, b in blocks):
            out.append(Finding("names", 0, "", f"the adapter computes some answers of "
                                               f"`{name}` without the port, and no line says "
                                               "so"))
    line = api.get("api", {}).get("line")
    if line and line not in " ".join(x.strip() for x in lines):
        out.append(Finding("names", 0, "", "the README does not carry the generated API "
                                           f"coverage line: {line!r}"))
    return out


# --- "answers unsupported for ..." -------------------------------------------------------------

_KINDS = {"float": float, "list": list, "dict": dict, "string": str, "bool": bool}


def _has_kind(v: Any, kind: type, depth: int = 0) -> bool:
    if kind is float and isinstance(v, float):
        return True
    if kind is not float and isinstance(v, kind) and not (kind is int and isinstance(v, bool)):
        return True
    if depth < 3 and isinstance(v, list):
        return any(_has_kind(x, kind, depth + 1) for x in v)
    if depth < 3 and isinstance(v, dict):
        return any(_has_kind(x, kind, depth + 1) for x in v.values())
    return False


def check_unsupported(lines: Sequence[str], manifest: Mapping[str, Any],
                      calls: Sequence[Call]) -> list[Finding]:
    tapes = [t for t in manifest.get("tapes", []) if isinstance(t, dict)]
    all_match = bool(tapes) and all(t.get("matched") == t.get("calls") for t in tapes)
    out = []
    for n, b in _blocks(lines):
        for m in re.finditer(r"answers?\s+`?unsupported`?\s+for\s+([^.;]*)", b):
            kinds = [k for k in _KINDS if re.search(rf"\b{k}s?\b", m.group(1))]
            if not kinds or not all_match:
                continue
            held = {k: sum(1 for c in calls if any(_has_kind(a, _KINDS[k], 1)
                                                    for a in [*c.args, *c.kwargs.values()]))
                    for k in kinds}
            if all(held.values()):
                out.append(Finding("unsupported", n, _clip(b), "the tapes hold calls with "
                                   + ", ".join(f"{held[k]:,} {k}" for k in kinds)
                                   + " arguments and every call matches, so the adapter "
                                     "does answer them"))
    return out


# --- branches ----------------------------------------------------------------------------------

def check_branches(lines: Sequence[str], manifest: Mapping[str, Any],
                   api: Mapping[str, Any] | None = None) -> list[Finding]:
    """With branch coverage in the manifest: the split into ported code stands (each miss
    there judged, no declaration the API report contradicts) and the README carries the
    generated line with both figures."""
    cov = manifest.get("coverage")
    if not isinstance(cov, Mapping) or "branches" not in cov:
        return []
    out = [Finding("branches", 0, "", p) for p in br.problems(cov, api)]
    if isinstance(cov.get("ported"), Mapping):
        want = br.line(cov)
        if want not in " ".join(x.strip() for x in lines):
            out.append(Finding("branches", 0, "", "the README does not carry the generated "
                                                  f"branch line: {want!r}"))
    return out


# --- all of it ---------------------------------------------------------------------------------

def check(root: Path, manifest: Mapping[str, Any], *, readme: Path | None = None,
          api: Mapping[str, Any] | None = None, version: str | None = None,
          names: Sequence[str] = ()) -> list[Finding]:
    """Every finding for the port at `root`; `names` are the port's package names, for
    telling its own install lines from others (default: the directory name and the
    manifest's port)."""
    path = readme or root / "README.md"
    lines = path.read_text(encoding="utf-8").split("\n")
    calls: list[Call] = []
    for t in manifest.get("tapes", []):
        if isinstance(t, dict) and (root / t["file"]).is_file():
            calls += load_tape(root / t["file"])
    own = list(names) or [root.name, str(manifest.get("port", "")),
                          root.name.removesuffix("-rs").removesuffix("-ts")]
    out = check_version(lines, version or package_version(root), own)
    out += check_tapes(lines, manifest, root)
    out += check_python(lines, manifest)
    out += check_unicode(lines, manifest, calls)
    out += check_mutation(lines, manifest)
    out += check_unsupported(lines, manifest, calls)
    out += check_branches(lines, manifest, api)
    if api is not None:
        out += check_names(lines, api)
    return out


__all__ = ["UNICODE", "Finding", "check", "check_branches", "check_mutation", "check_names",
           "check_python", "check_tapes", "check_unicode", "check_unsupported", "check_version",
           "package_version"]
