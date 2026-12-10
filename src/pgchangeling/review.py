"""Blind review of surviving mutants: before a survivor may be called equivalent, try to
kill it another way.

A survivor of `mutate` is a change no tape call noticed. A person (or an agent) then says
why: equivalent, out of the replay's reach, or a call the tapes lack. That reason is a
claim, and the audit of 10 December found claims that were wrong: a mutant the port's own
unit test kills, and a mutant a compact JSON request kills, were both called equivalent.

The review here never reads the reason. It is given only where the mutant is and what it
changes, and for each survivor it:

1. applies the mutant to a copy of the tree and builds it (a build failure: *unviable*);
2. **probes** it through the port's public answer with generated inputs: calls made by
   changing one or two places of a recorded call, its state included, or of a base call
   for each public function a fresh-input spec lists (recorded or not). The values come
   from the shared probe library (wide characters at each position of a text, regular
   expression syntax and character classes, boundary numbers) and from near the old value
   (ints and floats moved and flipped, text emptied, doubled and padded, lists and dicts
   emptied and reordered, an element added to a list); two places change together where a
   pattern and the text it reads, or a wide character and a flag beside it, decide the
   answer. Each is sent as the replay sends it and answered by the unchanged port and the
   mutant; any answer that differs is a call the tapes lack: *killed by probe*;
3. sends recorded calls again in spellings the replay never uses (compact separators, raw
   UTF-8, keys in another order); a difference there is *out of reach*: reachable through
   the port, but not by a replay;
4. runs the port's own tests (`--test`, each a shell command) on the mutant; a failure is
   *killed by tests*;
5. otherwise the mutant is *equivalent*, as far as this review can tell.

Only then are the claims joined, and each is marked as agreeing or refuted. "Out of
reach" is never counted as equivalent, and neither it nor equivalence counts as killed:
the reviewed score is killed / (killed + survived - equivalent by review).
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import random
import re
import signal
import subprocess
import tempfile
import threading
import tomllib
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from . import Adapter, Call, _judge, load_tape
from .fresh import Fn
from .mutate import LANGS, Mutant, Plan, _copy_tree, _pool_init, _shell, apply, find_mutants
from .probes import default_value, positional, probes_for, regex_probes

TOOL = (__package__ or "changeling").rsplit(".", 1)[-1]
VERDICTS = ("killed by probe", "out of reach", "killed by tests", "equivalent",
            "killed by tapes", "unviable", "stale")
CLAIMS = ("equivalent", "out of reach", "in tests", "killed elsewhere", "other", "none")

# --- what a survivor claims ----------------------------------------------------------------


def claim_class(why: str | None, cls: str | None = None) -> str:
    """The class of a written reason: equivalent, out of reach, in tests (the mutant is in
    test code), killed elsewhere (by a tape the run left out), other, or none."""
    text = (why or "").strip().lower()
    c = (cls or "").strip().lower()
    if not text and not c:
        return "none"
    if c == "equivalent" or text.startswith("equivalent"):
        return "equivalent"
    if "unit test" in text or "cfg(test)" in text or "test module" in text:
        return "in tests"
    if re.search(r"\b(killed|detected) by\b", text):
        return "killed elsewhere"
    if c in ("unreachable", "out of reach") or "reach" in text:
        return "out of reach"
    return "other"


# A survivor is one mutant: file:line, change and, when the run recorded it, the column
# (two mutants on one line with one change differ only there).
Ident = tuple[str, str, int | None]


def ident(s: Mapping[str, Any]) -> Ident:
    col = s.get("col")
    return (str(s["where"]), str(s["change"]), col if isinstance(col, int) else None)


def covers(a: Ident, b: Ident) -> bool:
    """Whether two identities can name the same mutant: same place and change, and the same
    column unless one of them has none (written before columns were recorded)."""
    return a[:2] == b[:2] and (a[2] is None or b[2] is None or a[2] == b[2])


def claim_for(claims: Mapping[Ident, Mapping[str, str]], key: Ident
              ) -> Mapping[str, str] | None:
    """The claim for one survivor: its own, else one written without a column for its place
    and change, else, for a survivor without a column, the only claim at that place."""
    if key in claims:
        return claims[key]
    if (key[0], key[1], None) in claims:
        return claims[(key[0], key[1], None)]
    if key[2] is None:
        near = [c for k, c in claims.items() if k[:2] == key[:2]]
        if len(near) == 1:
            return near[0]
    return None


def claims_from(manifest: Mapping[str, Any], spec: Path | None = None
                ) -> dict[Ident, dict[str, str]]:
    """Each survivor's written reason, keyed by (where, change, col): from the manifest's
    `mutation.survivors[].why`, then from `[[survivor]]` tables (`where`, `change`, `col`,
    `class`, `why`) in a TOML file such as `qa/spec.toml`, which win. A claim without a
    column covers every mutant with that place and change."""
    out: dict[Ident, dict[str, str]] = {}
    for s in (manifest.get("mutation") or {}).get("survivors", []):
        if s.get("why"):
            out[ident(s)] = {"why": s["why"], "class": claim_class(s["why"])}
    if spec is not None and spec.exists():
        data = tomllib.loads(spec.read_text(encoding="utf-8"))
        for s in data.get("survivor", []):
            if "where" in s and "change" in s:
                out[ident(s)] = {
                    "why": s.get("why", ""), "class": claim_class(s.get("why"), s.get("class"))}
    return out


def agreement(claim: str, verdict: str) -> str:
    """How a claim stands against the review's verdict: agrees, refuted, unexplained (no
    claim) or stale (the mutant is no longer a survivor as written)."""
    if verdict in ("stale", "unviable", "killed by tapes"):
        return "stale"
    if claim == "none":
        return "unexplained"
    if verdict == "killed by probe":
        # A call the replay can send tells them apart: only a tape left out of the run
        # (killed elsewhere) or test code explains that.
        return "agrees" if claim in ("killed elsewhere", "in tests") else "refuted"
    if verdict in ("out of reach", "killed by tests"):
        return "refuted" if claim == "equivalent" else "agrees"
    return "agrees"


# --- finding the mutant again ---------------------------------------------------------------

def _read(path: Path) -> str:
    """The file's text with its line endings as they are (Path.read_text has no newline
    argument before Python 3.13)."""
    with open(path, encoding="utf-8", newline="") as f:
        return f.read()


def resolve(root: Path, where: str, change: str, col: int | None = None) -> list[Mutant]:
    """The mutants of the current source at `where` (file:line) that make `change`, at
    column `col` when it is given."""
    file, _, line = where.rpartition(":")
    lang = LANGS.get(Path(file).suffix)
    path = root / file
    if lang is None or not line.isdigit() or not path.is_file():
        return []
    src = _read(path)
    return [m for m in find_mutants(src, lang, file)
            if m.line == int(line) and m.change == change and (col is None or m.col == col)]


def source_digest(root: Path, files: Iterable[str]) -> str:
    """One sha256 over the given files (sorted), so a review can be tied to a source."""
    h = hashlib.sha256()
    for rel in sorted(set(files)):
        h.update(rel.encode())
        h.update(b"\0")
        h.update((root / rel).read_bytes())
        h.update(b"\0")
    return h.hexdigest()


# --- generated inputs ------------------------------------------------------------------------

def _variants(v: Any) -> list[Any]:
    """Values near `v` of the same kind, and a few of another kind."""
    if isinstance(v, bool):
        return [not v, int(v)]
    if isinstance(v, int):
        return [v + 1, v - 1, -v, 0, 2 * v, 2**64 + 1, -(2**63)]
    if isinstance(v, float):
        return [-v, 0.0, -0.0, v * 2, v / 3, v + 1, 1e300, 5e-324, round(v)]
    if isinstance(v, str):
        return ["", v.upper(), v.lower(), f" {v} ", v + v, v[:-1], v[1:], v + "٣",
                "é" + v, v.replace("1", "١"), v + " ", v.title()]
    if isinstance(v, list):
        return [[], v[::-1], v[:-1], v + v[:1]]
    if isinstance(v, dict):
        items = list(v.items())
        return [{}, dict(items[::-1]), dict(items[1:])]
    if v is None:
        return [0, "", []]
    return []


def _paths(v: Any, depth: int = 0, path: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    """Every place in a value that a probe may change, to three levels deep."""
    out = [path]
    if depth < 3 and isinstance(v, list):
        for i, x in enumerate(v[:8]):
            out += _paths(x, depth + 1, (*path, i))
    elif depth < 3 and isinstance(v, dict):
        for k in list(v)[:8]:
            out += _paths(v[k], depth + 1, (*path, k))
    return out


def _get(v: Any, path: tuple[Any, ...]) -> Any:
    for p in path:
        v = v[p]
    return v


def _put(v: Any, path: tuple[Any, ...], new: Any) -> Any:
    if not path:
        return new
    head, rest = path[0], path[1:]
    if isinstance(v, list):
        return [*v[:head], _put(v[head], rest, new), *v[head + 1:]]
    return {**v, head: _put(v[head], rest, new)}


# Two changes at once: a pattern in one text place and a text it might wrongly match in
# another (a class in a word the state holds, and the word the call asks about).
PAIR_PATTERNS = ("[\\d]", "[\\s]", "[\\w]", "[^\\d]", "[\\D]", "\\d", ".")
PAIR_TEXTS = ("i", "I", "\u0130", "\u0131", "1", " ", "_", "\u0661")

# A slot is a place a probe may change: ("value", path) replaces the value there, and
# ("append", path) adds an element to the list there.
Slot = tuple[str, tuple[Any, ...]]


def _slots(body: Any, depth: int = 0, path: tuple[Any, ...] = ()) -> list[Slot]:
    """The places in a call body (args, kwargs and state) a probe may change: each value to
    three levels deep (a list's arguments each, a nested list's first element), and the end
    of each nested list."""
    out: list[Slot] = [("value", path)] if len(path) >= 2 else []
    if depth < 4 and isinstance(body, list):
        if len(path) >= 2:
            out.append(("append", path))
        for i, x in enumerate(body if len(path) < 2 else body[:1]):
            out += _slots(x, depth + 1, (*path, i))
    elif depth < 4 and isinstance(body, dict):
        for k in list(body)[:8]:
            out += _slots(body[k], depth + 1, (*path, k))
    return out


def _library(v: Any) -> list[Any]:
    """Values from the shared probe library for a place that now holds `v`."""
    if isinstance(v, bool):
        return [None]
    if isinstance(v, int):
        return [p.value for p in probes_for("int")]
    if isinstance(v, float):
        return [p.value for p in probes_for("float")]
    if isinstance(v, str):
        lib = [p.value for p in probes_for("str") if len(p.value) <= 64]
        return ([p.value for p in positional(v)] + [p.value for p in regex_probes()]
                + list(PAIR_TEXTS) + lib)
    return []


def _additions(items: list[Any]) -> list[Any]:
    """Elements to add to a list that holds `items`."""
    if not items or all(isinstance(x, str) for x in items):
        return [p.value for p in regex_probes()] + list(PAIR_TEXTS) + ["", " "]
    return _variants(items[0]) + _library(items[0])[:40]


def _textual(body: Any, slot: Slot) -> bool:
    old = _get(body, slot[1])
    if slot[0] == "append":
        return isinstance(old, list) and all(isinstance(x, str) for x in old)
    return isinstance(old, str)


def _scalar(body: Any, slot: Slot) -> bool:
    old = _get(body, slot[1])
    return slot[0] == "value" and (old is None or isinstance(old, (bool, int, float)))


def _change(body: Any, slot: Slot, new: Any) -> Any:
    kind, path = slot
    if kind == "append":
        return _put(body, path, [*_get(body, path), new])
    return _put(body, path, new)


def _values(body: Any, slot: Slot) -> list[Any]:
    old = _get(body, slot[1])
    if slot[0] == "append":
        return _additions(old)
    seen = {_spelled(old)}
    out = []
    for v in _variants(old) + _library(old):
        key = _spelled(v)
        if key not in seen:
            seen.add(key)
            out.append(v)
    return out


def _related(a: Slot, b: Slot) -> bool:
    """Whether two slots overlap: one inside the other, or both inside one list."""
    pa, pb = a[1], b[1]
    if pa[:len(pb)] == pb or pb[:len(pa)] == pa:
        return True
    return len(pa) > 2 and len(pb) > 2 and pa[:-1] == pb[:-1] and isinstance(pa[-1], int)


def _singles(body: Any, sl: Slot) -> Iterator[Any]:
    for v in _values(body, sl):
        yield _change(body, sl, v)


def _pattern_pairs(body: Any, a: Slot, b: Slot, ends: Sequence[str]) -> Iterator[Any]:
    """A pattern in slot `a` and a text it might match in slot `b`, each alone and followed
    by a common ending of the text `b` holds (so a pattern that must match a whole word's
    end, "[\\d]s" against "is", is reached)."""
    old = _get(body, b[1])
    tails = list(dict.fromkeys(["", old[-1:] if isinstance(old, str) else "", *ends]))
    for pat in PAIR_PATTERNS:
        for word in PAIR_TEXTS:
            for tail in tails:
                yield _change(_change(body, a, pat + tail), b, word + tail)


def _wide_pairs(body: Any, a: Slot, b: Slot) -> Iterator[Any]:
    """A wide character in the text at `a`, with the scalar at `b` changed too."""
    for wide in positional(_get(body, a[1])):
        for other in _variants(_get(body, b[1]))[:3]:
            yield _change(_change(body, a, wide.value), b, other)


def _candidates(body: dict[str, Any], ends: Mapping[tuple[Any, ...], Sequence[str]]
                ) -> Iterator[dict[str, Any]]:
    """New bodies from one recorded body, taken in turn from one stream per place (its
    values, first to last) and one per pair of places (a pattern and a text in two text
    places; a wide character in a text place and a scalar beside it changed), so every
    place and pair gets its first values before any gets more. `ends` gives, per place,
    the endings common in the texts the tapes put there."""
    slots = _slots(body)
    text = [sl for sl in slots if _textual(body, sl)]
    streams: list[Iterator[Any]] = []
    for sl in slots:
        streams.append(_singles(body, sl))
    for a in text:
        for b in text:
            if a != b and not _related(a, b):
                streams.append(_pattern_pairs(body, a, b, ends.get(b[1], ())))
    for a in (sl for sl in text if sl[0] == "value"):
        for b in (sl for sl in slots if _scalar(body, sl) and not _related(a, sl)):
            streams.append(_wide_pairs(body, a, b))
    return _round_robin(streams)


def _ends(calls: Sequence[Call], most: int = 2) -> dict[tuple[Any, ...], list[str]]:
    """Per text argument of a function's recorded calls, its commonest last characters."""
    seen: dict[tuple[Any, ...], Counter[str]] = {}
    for c in calls:
        for i, a in enumerate(c.args):
            if isinstance(a, str) and a:
                seen.setdefault(("args", i), Counter())[a[-1]] += 1
        for k, v in c.kwargs.items():
            if isinstance(v, str) and v:
                seen.setdefault(("kwargs", k), Counter())[v[-1]] += 1
    return {path: [ch for ch, _ in n.most_common(most)] for path, n in seen.items()}


def _bases(calls: Sequence[Call], rng: random.Random, most: int = 3) -> list[Call]:
    """Up to `most` recorded calls of one function: one of each of its commonest shapes
    (argument count and types, keyword names, whether it carries state), then others of
    those shapes until there are `most`."""
    shapes: dict[Any, list[Call]] = {}
    for c in calls:
        key = (tuple(type(a).__name__ for a in c.args), tuple(sorted(c.kwargs)),
               tuple(sorted(c.state or {})))
        shapes.setdefault(key, []).append(c)
    groups = [rng.sample(g, min(len(g), most))
              for g in sorted(shapes.values(), key=len, reverse=True)[:most]]
    out = [g[0] for g in groups]
    for g in groups:
        out += g[1:most - len(out) + 1] if len(out) < most else []
    return out[:most]


def _spec_base(fn: Fn, rng: random.Random) -> Call:
    if fn.base is not None:
        args, kwargs = list(fn.base[0]), dict(fn.base[1])
    elif fn.gen is not None:
        a, k = fn.gen(rng)
        args, kwargs = list(a), dict(k)
    else:
        args, kwargs = [default_value(d) for d in fn.params], {}
    return Call(fn=fn.target, args=args, kwargs=kwargs)


def _from_base(base: Call, ends: Mapping[tuple[Any, ...], Sequence[str]]) -> Iterator[Call]:
    body: dict[str, Any] = {"args": base.args, "kwargs": base.kwargs}
    if base.state is not None:
        body["state"] = base.state
    for new in _candidates(body, ends):
        yield Call(fn=base.fn, args=new["args"], kwargs=new["kwargs"],
                   state=new.get("state", base.state))


def _round_robin(its: list[Iterator[Any]]) -> Iterator[Any]:
    live = list(its)
    while live:
        for it in list(live):
            nxt = next(it, None)
            if nxt is None:
                live.remove(it)
            else:
                yield nxt


def generate(calls: Sequence[Call], n: int, seed: int = 0,
             functions: Sequence[Fn] = ()) -> list[Call]:
    """`n` new calls, spread over the functions round robin: the recorded functions and
    each public function in `functions` (a fresh-input spec's), recorded or not. Each is a
    call (recorded, or the spec's base call) with one or two places changed, the state's
    included, to values from the shared probe library (`probes.py`: wide characters at each
    position, regular expression syntax, boundary numbers) and near the old value. The
    same calls, functions and seed always give the same list."""
    if n <= 0 or not (calls or functions):
        return []
    rng = random.Random(seed)
    by_fn: dict[str, list[Call]] = {}
    for c in calls:
        by_fn.setdefault(c.fn, []).append(c)
    bases: dict[str, list[Call]] = {fn: _bases(cs, rng) for fn, cs in sorted(by_fn.items())}
    for f in functions:
        bases.setdefault(f.target, []).append(_spec_base(f, rng))
    per_fn = [_round_robin([_from_base(b, _ends(by_fn.get(fn, []))) for b in bs])
              for fn, bs in sorted(bases.items())]
    seen: set[str] = set()
    out: list[Call] = []
    for call in _round_robin(per_fn):
        try:
            key = json.dumps(call.model_dump(include={"fn", "args", "kwargs", "state"}),
                             allow_nan=False, sort_keys=True)
        except ValueError:
            continue
        if key in seen:
            continue
        seen.add(key)
        out.append(call)
        if len(out) >= n:
            break
    return out


def _spelled(v: Any) -> str:
    try:
        return json.dumps(v, allow_nan=False)
    except (TypeError, ValueError):
        return repr(v)


def _request(call: Call) -> dict[str, Any]:
    req: dict[str, Any] = {"fn": call.fn, "args": call.args, "kwargs": call.kwargs}
    if call.state is not None:
        req["state"] = call.state
    return req


# How the replay spells a request, and the spellings it never uses.
ENCODINGS: dict[str, Callable[[dict[str, Any]], str]] = {
    "replay": lambda r: json.dumps(r),
    "compact": lambda r: json.dumps(r, separators=(",", ":")),
    "utf-8": lambda r: json.dumps(r, ensure_ascii=False),
    "compact utf-8": lambda r: json.dumps(r, separators=(",", ":"), ensure_ascii=False),
    "keys reversed": lambda r: json.dumps(dict(reversed(list(r.items())))),
}


@dataclass
class Probe:
    kind: str  # generated | <an encoding other than replay>
    line: str  # the request, without the newline


def probes(calls: Sequence[Call], n: int, seed: int = 0, *, generated: int | None = None,
           functions: Sequence[Fn] = ()) -> list[Probe]:
    """`generated` calls (default `n`) spelled as the replay spells them, then up to `n`
    recorded calls in each spelling the replay never uses."""
    made = generate(calls, n if generated is None else generated, seed, functions)
    out = [Probe("generated", ENCODINGS["replay"](_request(c))) for c in made]
    sample = list(calls)
    random.Random(seed + 1).shuffle(sample)
    sample = sample[:n]
    for name, enc in ENCODINGS.items():
        if name == "replay":
            continue
        for c in sample:
            plain = ENCODINGS["replay"](_request(c))
            line = enc(_request(c))
            if line != plain:
                out.append(Probe(name, line))
    return out


# --- talking to a port ----------------------------------------------------------------------

# One answer: ("json", value), ("text", line), ("timeout", "") or ("exit", "").
Answer = tuple[str, Any]


def _stop(proc: subprocess.Popen[str]) -> None:
    """Kill the adapter, and its process group when it leads one."""
    if os.name == "posix":
        with suppress(ProcessLookupError, PermissionError):
            if os.getpgid(proc.pid) == proc.pid:
                os.killpg(proc.pid, signal.SIGKILL)
    if proc.poll() is None:
        proc.kill()
    with suppress(Exception):
        proc.wait(timeout=5)


class Session:
    """A port's adapter, asked one line at a time; it starts again after a timeout or an
    exit, so one hung call does not lose the rest."""

    def __init__(self, argv: Sequence[str], cwd: Path, timeout_s: float) -> None:
        self.adapter = Adapter(argv, cwd=cwd, timeout_s=timeout_s)
        self.timeout_s = timeout_s
        self.proc: subprocess.Popen[str] | None = None
        self.lines: queue.Queue[str | None] = queue.Queue()

    def _start(self) -> subprocess.Popen[str]:
        proc = self.adapter.start()
        self.lines = queue.Queue()
        lines = self.lines

        def pump() -> None:
            assert proc.stdout is not None
            try:
                for line in proc.stdout:
                    lines.put_nowait(line)
            except (OSError, ValueError):
                pass
            finally:
                lines.put_nowait(None)

        threading.Thread(target=pump, daemon=True).start()
        return proc

    def ask(self, line: str) -> Answer:
        if self.proc is None:
            self.proc = self._start()
        proc = self.proc
        assert proc.stdin is not None
        box: list[BaseException] = []

        def write() -> None:
            assert proc.stdin is not None
            try:
                proc.stdin.write(line + "\n")
                proc.stdin.flush()
            except BaseException as exc:  # noqa: BLE001  (reported below)
                box.append(exc)

        t = threading.Thread(target=write, daemon=True)
        t.start()
        t.join(self.timeout_s)
        try:
            if t.is_alive():
                raise queue.Empty
            if box:
                return self._restart("exit")
            got = self.lines.get(timeout=self.timeout_s)
        except queue.Empty:
            return self._restart("timeout")
        if got is None:
            return self._restart("exit")
        try:
            return ("json", json.loads(got))
        except ValueError:
            return ("text", got.rstrip("\n"))

    def _restart(self, why: str) -> Answer:
        if self.proc is not None:
            _stop(self.proc)
        self.proc = None
        return (why, "")

    def close(self) -> None:
        if self.proc is not None:
            _stop(self.proc)
            self.proc = None


def same(base: Answer, got: Answer) -> bool:
    """Whether the mutant's answer is the unchanged port's, by the replay's own rules."""
    if base[0] != "json":
        return base == got
    if got[0] != "json":
        return False
    a, b = base[1], got[1]
    if not (isinstance(a, dict) and isinstance(b, dict)):
        return bool(a == b)
    if a.get("unsupported") or b.get("unsupported"):
        return bool(a.get("unsupported")) and bool(b.get("unsupported"))
    if a.get("error") is not None:
        call = Call(fn="", error=str(a["error"]))
    elif "result" in a:
        call = Call(fn="", result=a["result"])
    else:
        return bool(a == b)
    return _judge(call, b).ok


def answers(argv: Sequence[str], cwd: Path, lines: Sequence[str],
            timeout_s: float) -> list[Answer]:
    s = Session(argv, cwd, timeout_s)
    try:
        return [s.ask(line) for line in lines]
    finally:
        s.close()


def first_difference(argv: Sequence[str], cwd: Path, probe_list: Sequence[Probe],
                     base: Sequence[Answer | None], timeout_s: float,
                     kinds: Callable[[str], bool]) -> tuple[int, Answer] | None:
    """The first probe of the chosen kinds that the mutant answers differently, with its
    answer; None when it answers every one as the unchanged port did. Probes the unchanged
    port did not answer (None in `base`) are skipped."""
    s = Session(argv, cwd, timeout_s)
    try:
        for i, (p, b) in enumerate(zip(probe_list, base, strict=True)):
            if b is None or not kinds(p.kind):
                continue
            got = s.ask(p.line)
            if not same(b, got):
                return i, got
        return None
    finally:
        s.close()


# --- the review ------------------------------------------------------------------------------

@dataclass
class ReviewPlan:
    plan: Plan  # root, files (the mutated source), build, replay, tapes, timeout, link, ignore
    tests: list[str] = field(default_factory=list)  # the port's own tests, shell commands
    probes: int = 300  # recorded calls sent in each spelling the replay never uses
    generated: int = 5000  # generated calls (see `generate`)
    functions: list[Fn] = field(default_factory=list)  # public functions, from a fresh spec
    seed: int = 0
    test_timeout_s: float = 900.0
    recheck: bool = True  # replay the tapes on a survivor that matches more than one mutant


@dataclass
class Verdict:
    where: str
    change: str
    verdict: str
    evidence: str = ""
    candidates: int = 1
    col: int | None = None


def _short(text: str, n: int = 240) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[:n - 3] + "..."


def _baseline(rp: ReviewPlan, work: Path, probe_list: Sequence[Probe]) -> list[Answer | None]:
    """The unchanged port's answer to each probe, asked twice; a probe answered differently
    the two times, or not answered, is left out (None)."""
    lines = [p.line for p in probe_list]
    one = answers(rp.plan.replay, work, lines, rp.plan.timeout_s)
    two = answers(rp.plan.replay, work, lines, rp.plan.timeout_s)
    return [a if a[0] in ("json", "text") and same(a, b) else None
            for a, b in zip(one, two, strict=True)]


def _tapes_kill(rp: ReviewPlan, work: Path) -> bool:
    from . import replay

    for path in rp.plan.tapes:
        full = path if path.is_absolute() else rp.plan.root / path
        results = replay(load_tape(full),
                         Adapter(rp.plan.replay, cwd=work, timeout_s=rp.plan.timeout_s))
        if not all(r.ok for r in results):
            return True
    return False


def _judge_one(rp: ReviewPlan, work: Path, m: Mutant, probe_list: Sequence[Probe],
               base: Sequence[Answer | None], recheck: bool) -> tuple[str, str]:
    path = work / m.file
    original = _read(path)
    try:
        path.write_text(apply(original, m), encoding="utf-8", newline="")
        if rp.plan.build:
            ok, tail = _shell(rp.plan.build, work, rp.plan.build_timeout_s)
            if not ok:
                return "unviable", _short(tail.strip().splitlines()[-1] if tail.strip() else "")
        if recheck and _tapes_kill(rp, work):
            return "killed by tapes", "a tape call fails on this mutant now"
        hit = first_difference(rp.plan.replay, work, probe_list, base, rp.plan.timeout_s,
                               lambda k: k == "generated")
        if hit is not None:
            i, got = hit
            return "killed by probe", _short(f"request {probe_list[i].line} answered "
                                             f"{_show(got)}, unchanged port {_show(base[i])}")
        hit = first_difference(rp.plan.replay, work, probe_list, base, rp.plan.timeout_s,
                               lambda k: k != "generated")
        if hit is not None:
            i, got = hit
            return "out of reach", _short(f"{probe_list[i].kind} request {probe_list[i].line}"
                                          f" answered {_show(got)}, unchanged port "
                                          f"{_show(base[i])}")
        for cmd in rp.tests:
            ok, tail = _shell(cmd, work, rp.test_timeout_s)
            if not ok:
                last = [ln for ln in tail.strip().splitlines() if ln.strip()][-3:]
                return "killed by tests", _short(f"{cmd} fails: " + " | ".join(last))
        return "equivalent", "no probe and no test told it from the unchanged port"
    finally:
        path.write_text(original, encoding="utf-8", newline="")


def _show(a: Answer | None) -> str:
    if a is None:
        return "nothing"
    if a[0] == "json":
        return json.dumps(a[1])[:120]
    return a[0] if not a[1] else f"{a[0]} {a[1][:80]!r}"


def _review_survivor(rp: ReviewPlan, work: Path, survivor: Sequence[Any],
                     probe_list: Sequence[Probe], base: Sequence[Answer | None]) -> Verdict:
    where, change = str(survivor[0]), str(survivor[1])
    col = survivor[2] if len(survivor) > 2 and isinstance(survivor[2], int) else None
    found = resolve(work, where, change, col)
    if not found:
        return Verdict(where, change, "stale", "no such mutant in the current source", 0,
                       col)
    results = []
    for m in found:
        recheck = rp.recheck and len(found) > 1
        results.append(_judge_one(rp, work, m, probe_list, base, recheck))
    live = [r for r in results if r[0] != "killed by tapes"]
    if not live:
        return Verdict(where, change, "killed by tapes", results[0][1], len(found), col)
    # Of several mutants that fit, the one closest to equivalent is the survivor.
    order = {v: i for i, v in enumerate(("equivalent", "out of reach", "killed by tests",
                                         "killed by probe", "unviable"))}
    best = min(live, key=lambda r: order.get(r[0], len(order)))
    return Verdict(where, change, best[0], best[1], len(found), col)


_WORKER: dict[str, Any] = {}


def _start_worker(rp: ReviewPlan, tmp: str, probe_list: Sequence[Probe],
                  base: Sequence[Answer | None]) -> None:
    work = Path(tmp) / f"r{os.getpid()}"
    _copy_tree(rp.plan, work)
    if rp.plan.build:
        _shell(rp.plan.build, work, rp.plan.build_timeout_s)
    _WORKER.update(rp=rp, work=work, probes=probe_list, base=base)


def _in_worker(survivor: Sequence[Any]) -> Verdict:
    return _review_survivor(_WORKER["rp"], _WORKER["work"], survivor, _WORKER["probes"],
                            _WORKER["base"])


def review(rp: ReviewPlan, survivors: Sequence[Sequence[Any]], *, jobs: int = 1,
           progress: Callable[[Verdict], None] | None = None) -> dict[str, Any]:
    """Review each survivor, given only as (where, change[, col]). Returns the report, without
    any claim: join them afterwards with `join`."""
    calls: list[Call] = []
    for p in rp.plan.tapes:
        calls += load_tape(p if p.is_absolute() else rp.plan.root / p)
    probe_list = probes(calls, rp.probes, rp.seed, generated=rp.generated,
                        functions=rp.functions)
    verdicts: list[Verdict] = []
    with tempfile.TemporaryDirectory(prefix="changeling-review-") as tmp:
        work = Path(tmp) / "base"
        _copy_tree(rp.plan, work)
        if rp.plan.build:
            ok, tail = _shell(rp.plan.build, work, rp.plan.build_timeout_s)
            if not ok:
                raise RuntimeError(f"the unchanged port does not build:\n{tail}")
        for cmd in rp.tests:
            ok, tail = _shell(cmd, work, rp.test_timeout_s)
            if not ok:
                raise RuntimeError(f"the port's own tests fail on the unchanged port: {cmd}\n"
                                   f"{tail}")
        base = _baseline(rp, work, probe_list)
        jobs = max(1, min(jobs, len(survivors) or 1))
        if jobs == 1:
            for s in survivors:
                v = _review_survivor(rp, work, s, probe_list, base)
                verdicts.append(v)
                if progress:
                    progress(v)
        else:
            with ProcessPoolExecutor(max_workers=jobs, initializer=_pool_init,
                                     # the probes are already made: a worker needs no
                                     # spec functions, whose module cannot be pickled
                                     initargs=(_start_worker, replace(rp, functions=[]),
                                               tmp, probe_list, base)) as pool:
                for v in pool.map(_in_worker, survivors):
                    verdicts.append(v)
                    if progress:
                        progress(v)
    kinds = Counter(p.kind for p in probe_list)
    answered = Counter(p.kind for p, b in zip(probe_list, base, strict=True) if b is not None)
    return {
        "review": {
            "tool": f"{TOOL} review",
            "blind": "the review saw each survivor's place and change, never its reason",
            "source_sha256": source_digest(rp.plan.root, rp.plan.files),
            "files": sorted(rp.plan.files),
            "tests": list(rp.tests),
            "probes": {"seed": rp.seed, "sent": dict(kinds), "answered": dict(answered)},
            "counts": dict(Counter(v.verdict for v in verdicts)),
        },
        "survivors": [{"where": v.where, "change": v.change,
                       **({"col": v.col} if v.col is not None else {}), "verdict": v.verdict,
                       "evidence": v.evidence,
                       **({"candidates": v.candidates} if v.candidates != 1 else {})}
                      for v in verdicts],
    }


def join(report: Mapping[str, Any], claims: Mapping[Ident, Mapping[str, str]],
         mutation: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The review with each survivor's claim and how it stands, a refutation rate and the
    reviewed score: killed / (killed + survived - equivalent by review)."""
    rows = []
    for s in report["survivors"]:
        c = claim_for(claims, ident(s))
        cls = c["class"] if c else "none"
        rows.append({**s, "claim": cls, **({"why": c["why"]} if c and c.get("why") else {}),
                     "stands": agreement(cls, s["verdict"])})
    claimed_eq = [r for r in rows if r["claim"] == "equivalent"
                  and r["verdict"] not in ("stale", "unviable", "killed by tapes")]
    refuted = [r for r in rows if r["stands"] == "refuted"]
    summary = dict(report["review"])
    summary["stands"] = dict(Counter(r["stands"] for r in rows))
    summary["claims"] = dict(Counter(r["claim"] for r in rows))
    summary["refuted"] = len(refuted)
    summary["equivalence_claims"] = len(claimed_eq)
    summary["equivalence_refuted"] = sum(1 for r in claimed_eq if r["stands"] == "refuted")
    summary["refutation_rate"] = (round(summary["equivalence_refuted"] / len(claimed_eq), 4)
                                  if claimed_eq else None)
    if mutation is not None:
        killed, survived = int(mutation.get("killed", 0)), int(mutation.get("survived", 0))
        eq = sum(1 for r in rows if r["verdict"] == "equivalent")
        denom = killed + survived - eq
        summary["reviewed_score"] = round(killed / denom, 4) if denom > 0 else None
        summary["reviewed_score_rule"] = ("killed / (killed + survived - equivalent by "
                                          "review); out of reach and killed by tests or "
                                          "probe stay as not killed")
        summary["all_reviewed"] = len(rows) == survived
    return {"review": summary, "survivors": rows}


__all__ = ["CLAIMS", "ENCODINGS", "VERDICTS", "Ident", "Probe", "ReviewPlan", "Session",
           "Verdict", "agreement", "answers", "claim_class", "claim_for", "claims_from",
           "covers", "first_difference", "generate", "ident", "join", "probes", "resolve",
           "review", "same", "source_digest"]
