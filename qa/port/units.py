"""The units under release test: pgchangeling's replay and compare functions, called through
plain JSON values so that each call can be replayed from a tape.

Each function here has the name and arguments of its counterpart in
qa/oracle/documented.py (the oracle) and calls the real pgchangeling code: ``_close``,
``_judge``, ``match_rate``, ``cluster``, ``load_tape``, ``replay`` with a real ``Adapter``
and a real child process, and ``runner.is_sensitive``. Nothing here decides an answer; it
only builds pgchangeling's own objects from JSON and reads its answers back.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from pgchangeling import Adapter, Call, Recorder, Result
from pgchangeling import _close as pg_close
from pgchangeling import _judge as pg_judge
from pgchangeling import cluster as pg_cluster
from pgchangeling import load_tape as pg_load_tape
from pgchangeling import match_rate as pg_match_rate
from pgchangeling import replay as pg_replay
from pgchangeling import save_tape as pg_save_tape
from pgchangeling.runner import PrefixRunner
from pgchangeling.runner import is_sensitive as pg_is_sensitive
from pgchangeling.runner import scrubbed_env as pg_scrubbed_env

SILENT = "<silent>"
EXIT = "<exit>"
TIMEOUT_S = 0.5

# A port that answers the i-th request with the i-th scripted line (argv[1], JSON).
_FAKE_PORT = r"""
import json, sys
lines = json.loads(sys.argv[1])
for i, request in enumerate(sys.stdin):
    line = lines[i]
    if line == "<echo-state>":
        line = json.dumps({"result": json.loads(request).get("state", "<no state>")})
    if line == "<exit>":
        sys.exit(3)
    if line == "<silent>":
        continue
    sys.stdout.write(line + "\n")
    sys.stdout.flush()
"""


def close(a: Any, b: Any) -> str | None:
    return pg_close(a, b)


def _call(d: dict[str, Any]) -> Call:
    return Call(fn=str(d.get("fn", "m:f")), args=d.get("args", []), kwargs=d.get("kwargs", {}),
                result=d.get("result"), error=d.get("error"), state=d.get("state"))


def judge(call: dict[str, Any], answer: Any) -> dict[str, Any]:
    r = pg_judge(_call(call), answer if isinstance(answer, dict) else {})
    where = r.detail.removeprefix("differs at ") if r.kind == "value" else None
    return {"ok": r.ok, "kind": r.kind, "got_error": r.got_error, "where": where}


def match_rate(oks: list[bool]) -> float:
    if not isinstance(oks, list):
        raise TypeError("a list of verdicts")
    # match_rate reads only each result's ok and the count. A 10 MB list is about two
    # million verdicts, and the security probe's memory limit is for match_rate, not for
    # building its argument, so each verdict is a small object with an ok (as a Result has).
    return pg_match_rate([_Verdict(bool(ok)) for ok in oks])  # type: ignore[misc]


class _Verdict:
    __slots__ = ("ok",)

    def __init__(self, ok: bool) -> None:
        self.ok = ok


def cluster(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rs = []
    for d in results:
        kind = str(d.get("kind"))
        detail = f"differs at {d.get('where')}" if kind == "value" and d.get("where") else ""
        rs.append(Result(call=Call(fn=str(d.get("fn")), error=d.get("error")),
                         ok=bool(d.get("ok")), kind=kind, got_error=d.get("got_error"),
                         detail=detail))
    out = []
    for c in pg_cluster(rs):
        head = f"{c.fn}: {c.kind}"
        rest = c.summary[len(head):]
        sub = rest[2:rest.index(")")] if rest.startswith(" (") else ""
        out.append({"fn": c.fn, "kind": c.kind, "sub": sub, "n": len(c.results)})
    return out


def parse_tape(text: str) -> list[dict[str, Any]]:
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "tape.jsonl"
        p.write_text(text, encoding="utf-8")
        calls = pg_load_tape(p)
    return [c.model_dump() for c in calls]


def is_sensitive(name: str) -> bool:
    return pg_is_sensitive(name)


def replay(calls: list[dict[str, Any]], lines: list[str]) -> list[dict[str, Any]]:
    if not all(isinstance(c, dict) for c in calls) or not all(isinstance(x, str) for x in lines):
        raise TypeError("calls are objects and scripted lines are str")
    if len(lines) != len(calls):
        raise ValueError("one scripted line per call")
    for line in lines:
        if "\n" in line or "\r" in line:
            raise ValueError("a scripted answer is one line")
    adapter = Adapter([sys.executable, "-c", _FAKE_PORT, json.dumps(lines)],
                      timeout_s=TIMEOUT_S)
    out = []
    for r in pg_replay([_call(c) for c in calls], adapter):
        why = ("no answer" if r.detail.startswith("no answer") else
               "exited" if "exited" in r.detail else "") if r.kind == "crash" else ""
        out.append({"ok": r.ok, "kind": r.kind, "why": why})
    return out


_SESSION: dict[str, Any] = {"open": False, "calls": [], "lines": []}


def session_reset() -> str:
    _SESSION.update(open=False, calls=[], lines=[])
    return "none"


def session_start() -> str:
    _SESSION.update(open=True, calls=[], lines=[])
    return "alive"


def session_send(call: dict[str, Any], line: str) -> dict[str, Any]:
    if not _SESSION["open"]:
        raise RuntimeError("no session")
    _SESSION["calls"].append(call)
    _SESSION["lines"].append(line)
    last = replay(_SESSION["calls"], _SESSION["lines"])[-1]
    return {**last, "state": "dead" if last["kind"] == "crash" else "alive"}


_TARGET = {"f": "toy:f", "make": "toy:Box.make", "twice": "toy:Box.twice"}


def record(steps: list[dict[str, Any]], state: bool) -> dict[str, Any]:
    if not isinstance(steps, list) or not all(isinstance(s, dict) for s in steps):
        raise TypeError("steps are objects")
    for s in steps:
        if s.get("fn") not in _TARGET:
            raise ValueError("an unknown toy function")
    import toy

    toy.COUNT[0] = 0
    names = ["toy:COUNT"] if state else []
    with Recorder(list(_TARGET.values()), state=names) as rec:
        for s in steps:
            fn = {"f": toy.f, "make": toy.Box.make, "twice": toy.Box.twice}[s["fn"]]
            with contextlib.suppress(KeyError, TypeError):
                fn(*s.get("args", []), **s.get("kwargs", {}))
    return {"calls": [c.model_dump() for c in rec.calls], "skipped": rec.skipped}


def roundtrip(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "tape.jsonl"
        pg_save_tape(p, [Call.model_validate(c) for c in calls])
        return [c.model_dump() for c in pg_load_tape(p)]


def scrubbed(host: dict[str, str], extra: dict[str, Any], keep: list[str]) -> dict[str, str]:
    if not isinstance(host, dict) or not isinstance(extra, dict) or not isinstance(keep, list):
        raise TypeError("host and extra are objects, keep a list")
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in host.items()):
        raise TypeError("a host environment holds text")
    if not all(isinstance(k, str) for k in [*keep, *extra]):
        raise TypeError("variable names are text")
    if any(not k or "=" in k or "\0" in k or "\0" in v for k, v in host.items()):
        raise ValueError("not a name an environment can hold")
    saved = dict(os.environ)
    try:
        os.environ.clear()
        os.environ.update(host)
        return pg_scrubbed_env(extra, keep)
    finally:
        os.environ.clear()
        os.environ.update(saved)


def wrap(prefix: Any, argv: list[str]) -> list[str]:
    return PrefixRunner(prefix).wrap(argv)
