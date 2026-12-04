"""The oracle for pgchangeling's own release tests: its documented behaviour, written out.

pgchangeling has no upstream original to record. So the oracle is this module: a second,
independent implementation of what the README, the CHANGELOG and the docstrings promise
for the replay and compare functions, written from those words and not from the code. The
release tests record every case on this module and replay it on the real functions (through
qa/port/units.py), so a disagreement is either a bug in pgchangeling or a promise the
documents do not make; each one is looked at and the wrong side fixed.

The sources, quoted where a rule comes from:

- README "How it works": "Floats compare within a tolerance. Mismatches are grouped by
  function and kind (wrong value, wrong exception, not implemented, crash), biggest group
  first." "The match rate is the share of recorded calls the port answers the same way."
- README "The adapter protocol": one request line in, exactly one line back:
  {"result": ...}, {"error": "ExceptionTypeName"} or {"unsupported": true}. "An error
  matches when its name equals the name of the exception the original raised."
- README "Limits": "Errors are compared by exception type name only, not by message."
  "Floats compare with a relative tolerance of 1e-9 and an absolute tolerance of 1e-12."
- CHANGELOG 0.2.0: "Two whole numbers now compare exactly." "A whole number too large for
  a float (past about 1e308) no longer crashes a replay when it is compared with a float. It
  counts as a mismatch."
- README "Isolation": "a variable whose name looks like a secret (TOKEN, SECRET, API_KEY
  and similar) is never passed"; runner.py lists the words: TOKEN, SECRET, PASSWORD, PASSWD,
  CREDENTIAL, PRIVATE, API_KEY (or APIKEY), ACCESS_KEY (or ACCESSKEY), AUTH, SESSION,
  COOKIE, in any case, anywhere in the name.
- pgchangeling.Result: kind is one of match, value, error, unsupported, crash, protocol.
- pgchangeling.cluster docstring: "Failed results grouped by function and kind (and, for
  errors, the pair of exception types; for wrong values, the path where they differ),
  biggest group first." (The words after "types;" were added in 0.3.0, when the release
  tests found that a path holding " at " was cut short.)
- pgchangeling.load_tape: one JSON object per line, split on "\\n" only (U+0085, U+2028 and
  U+2029 may sit raw inside a recorded string); blank lines are skipped.

Every function takes and returns plain JSON values, so the recorder can write them to a
tape. The session functions keep one replay session in this module, so a call sequence can
walk its states: no session, alive, dead.
"""

from __future__ import annotations

import json
from typing import Any

REL_TOL = 1e-9
ABS_TOL = 1e-12
KINDS = ("match", "value", "error", "unsupported", "crash", "protocol")
SECRET_WORDS = ("TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL", "PRIVATE", "API_KEY",
                "APIKEY", "ACCESS_KEY", "ACCESSKEY", "AUTH", "SESSION", "COOKIE")


class ValidationError(ValueError):
    """A tape line that is not a call: not JSON, not an object, or a field of the wrong
    type. (pgchangeling reads tapes with pydantic, whose error has this name.)"""


# --- comparing two recorded values -----------------------------------------------------------

def _number(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


def close(a: Any, b: Any) -> str | None:
    """None when the recorded value ``a`` and the port's ``b`` count as equal, else the
    JSON path ("$", "$.key", "$[0]", "$[len]") of the first difference, keys in sorted
    order."""
    return _close(a, b, "$")


def _close(a: Any, b: Any, path: str) -> str | None:
    if isinstance(a, bool) or isinstance(b, bool):
        # JSON true and false are not the numbers 1 and 0
        return None if type(a) is type(b) and a == b else path
    if _number(a) and _number(b):
        if isinstance(a, int) and isinstance(b, int):
            return None if a == b else path  # whole numbers: exactly
        try:
            fa, fb = float(a), float(b)
        except OverflowError:
            return path  # a whole number past the float range never equals a float
        diff = abs(fa - fb)
        return None if diff <= max(REL_TOL * max(abs(fa), abs(fb)), ABS_TOL) else path
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b)):
            if key not in a or key not in b:
                return f"{path}.{key}"
            where = _close(a[key], b[key], f"{path}.{key}")
            if where is not None:
                return where
        return None
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return f"{path}[len]"
        for i, (x, y) in enumerate(zip(a, b, strict=True)):
            where = _close(x, y, f"{path}[{i}]")
            if where is not None:
                return where
        return None
    if type(a) is not type(b) and not (a is None or b is None):
        return path
    return None if a == b else path


# --- judging one answer ----------------------------------------------------------------------

def judge(call: dict[str, Any], answer: Any) -> dict[str, Any]:
    """The verdict on the port's ``answer`` (the JSON object it wrote back) to the recorded
    ``call`` ({"fn", "result", "error"}): {"ok", "kind", "got_error", "where"}. ``where`` is
    the path of a value difference, else None."""
    recorded_error = call.get("error")
    ans = answer if isinstance(answer, dict) else {}
    if ans.get("unsupported"):
        return _verdict(False, "unsupported")
    if "error" in ans:
        got = str(ans["error"])
        return _verdict(recorded_error == got, "match" if recorded_error == got else "error",
                        got_error=got)
    if "result" not in ans:
        return _verdict(False, "protocol")
    if recorded_error is not None:
        return _verdict(False, "error")
    where = close(call.get("result"), ans["result"])
    return _verdict(where is None, "match" if where is None else "value", where=where)


def _verdict(ok: bool, kind: str, *, got_error: str | None = None,
             where: str | None = None) -> dict[str, Any]:
    return {"ok": ok, "kind": kind, "got_error": got_error, "where": where}


def match_rate(oks: list[bool]) -> float:
    """The share of calls that matched; 0.0 for no calls. A list is required."""
    if not isinstance(oks, list):
        raise TypeError("a list of verdicts")
    return sum(1 for ok in oks if ok) / len(oks) if oks else 0.0


# --- grouping the mismatches -----------------------------------------------------------------

def cluster(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The failed results (``ok`` false) of ``results`` ({"fn", "ok", "kind", "error",
    "got_error", "where"}) in groups: by function and kind, errors also by the pair
    (recorded exception or "result", answered exception or "result"), value differences
    also by the path where they differ. Biggest group first, then by function, then kind.
    Each group: {"fn", "kind", "sub", "n"}."""
    groups: dict[tuple[str, str, str], int] = {}
    order: list[tuple[str, str, str]] = []
    for r in results:
        if r.get("ok"):
            continue
        kind = str(r.get("kind"))
        if kind == "error":
            sub = f"{r.get('error') or 'result'} -> {r.get('got_error') or 'result'}"
        elif kind == "value":
            sub = str(r.get("where") or "")
        else:
            sub = ""
        key = (str(r.get("fn")), kind, sub)
        if key not in groups:
            order.append(key)
            groups[key] = 0
        groups[key] += 1
    keys = sorted(order, key=lambda k: (-groups[k], k[0], k[1]))
    return [{"fn": f, "kind": k, "sub": s, "n": groups[(f, k, s)]} for f, k, s in keys]


# --- reading a tape --------------------------------------------------------------------------

_FIELDS = {"fn", "args", "kwargs", "result", "error", "state"}


def parse_tape(text: str) -> list[dict[str, Any]]:
    """The calls of a tape's text, each with every field filled in ({"fn", "args",
    "kwargs", "result", "error", "state"}). Lines are split on "\\n" only; a line of
    whitespace is skipped. The text must be a str."""
    if not isinstance(text, str):
        raise TypeError("a tape's text")
    out = []
    for line in text.split("\n"):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except ValueError as exc:
            raise ValidationError("not JSON") from exc
        if not isinstance(raw, dict):
            raise ValidationError("not an object")
        call = {"fn": raw.get("fn"), "args": raw.get("args", []),
                "kwargs": raw.get("kwargs", {}), "result": raw.get("result"),
                "error": raw.get("error"), "state": raw.get("state")}
        if not isinstance(call["fn"], str) or not isinstance(call["args"], list) or \
                not isinstance(call["kwargs"], dict) or \
                not (call["error"] is None or isinstance(call["error"], str)) or \
                not (call["state"] is None or isinstance(call["state"], dict)):
            raise ValidationError("a field of the wrong type")
        out.append(call)
    return out


# --- the scrubbed environment ----------------------------------------------------------------

def is_sensitive(name: str) -> bool:
    """True when an environment variable's name contains one of the secret words, in any
    case. The name must be a str."""
    if not isinstance(name, str):
        raise TypeError("a variable name")
    up = name.upper()
    return any(w in up for w in SECRET_WORDS)


# --- replaying a tape on a port --------------------------------------------------------------

SILENT = "<silent>"  # the port reads the request and writes nothing
EXIT = "<exit>"  # the port exits on reading the request
ECHO_STATE = "<echo-state>"  # the port answers with the request's state, or "<no state>"
# README "The adapter protocol": "When the tape was recorded with --state module:NAME, each
# request also carries "state"" -- and a call recorded without it carries none.


def replay(calls: list[dict[str, Any]], lines: list[str]) -> list[dict[str, Any]]:
    """Replay ``calls`` on a port that answers the i-th request with ``lines[i]`` (one line
    of text, or SILENT, or EXIT). Each verdict: {"ok", "kind", "why"}; ``why`` says why a
    crash is one ("no answer" or "exited"). Once the port has crashed, every later call is a
    crash for the same reason."""
    if not all(isinstance(c, dict) for c in calls) or not all(isinstance(x, str) for x in lines):
        raise TypeError("calls are objects and scripted lines are str")
    if len(lines) != len(calls):
        raise ValueError("one scripted line per call")
    for line in lines:
        if "\n" in line or "\r" in line:
            raise ValueError("a scripted answer is one line")
    out: list[dict[str, Any]] = []
    dead = ""
    for call, line in zip(calls, lines, strict=True):
        if dead:
            out.append({"ok": False, "kind": "crash", "why": dead})
            continue
        if line == SILENT:
            dead = "no answer"
        elif line == EXIT:
            dead = "exited"
        if dead:
            out.append({"ok": False, "kind": "crash", "why": dead})
            continue
        if line == ECHO_STATE:
            state = call.get("state")
            line = json.dumps({"result": state if state is not None else "<no state>"})
        try:
            answer = json.loads(line)
        except ValueError:
            out.append({"ok": False, "kind": "protocol", "why": ""})
            continue
        v = judge(call, answer)
        out.append({"ok": v["ok"], "kind": v["kind"], "why": ""})
    return out


# A session: the calls and scripted lines so far, so one call at a time can be replayed and
# the session's state carried from call to call.
_SESSION: dict[str, Any] = {"open": False, "calls": [], "lines": []}


def session_reset() -> str:
    _SESSION.update(open=False, calls=[], lines=[])
    return "none"


def session_start() -> str:
    _SESSION.update(open=True, calls=[], lines=[])
    return "alive"


def session_send(call: dict[str, Any], line: str) -> dict[str, Any]:
    """Send one more call, answered with ``line``; the verdict on it, and the session's
    state after it ("alive" or "dead"). Without a started session, RuntimeError."""
    if not _SESSION["open"]:
        raise RuntimeError("no session")
    _SESSION["calls"].append(call)
    _SESSION["lines"].append(line)
    last = replay(_SESSION["calls"], _SESSION["lines"])[-1]
    return {**last, "state": "dead" if last["kind"] == "crash" else "alive"}


# --- recording -------------------------------------------------------------------------------
#
# README "How it works", Record: "Each call's arguments and its result or exception type are
# saved to a tape ... A call whose values do not survive a JSON round trip is skipped and
# counted, never guessed." Recorder's docstring: "Only the outermost recorded call on a
# thread is kept, so a target that calls another target is one call, not two." A
# classmethod's first argument (the class) is passed on but not recorded. With state names,
# each call carries the named globals as they stood before it (sets as sorted lists);
# without, its state is null. pgchangeling._plain: text that cannot be written as UTF-8 (a
# lone surrogate) and NaN do not survive the round trip.
#
# The recorded targets are a small toy module, the same on both sides (qa/port/toy.py):
#   f(x, y=0): "boom" raises KeyError; "nan" returns NaN; "surrogate" returns a lone
#     surrogate; "set" returns a set; a negative int n returns f(-n, y) (a nested call);
#     anything else adds 1 to COUNT and returns [x, y].
#   Box.make(cls, x) (a classmethod): [class name, x].   Box.twice(x) (a staticmethod): x*2.

_TARGET = {"f": "toy:f", "make": "toy:Box.make", "twice": "toy:Box.twice"}


def _toy_f(x: Any, y: Any, count: list[int]) -> Any:
    if x == "boom":
        raise KeyError(x)
    if x in ("nan", "surrogate", "set"):
        return _UNRECORDABLE
    if isinstance(x, int) and not isinstance(x, bool) and x < 0:
        return _toy_f(-x, y, count)
    count[0] += 1
    return [x, y]


_UNRECORDABLE = object()


def record(steps: list[dict[str, Any]], state: bool) -> dict[str, Any]:
    """The tape a Recorder writes while ``steps`` ({"fn": "f" | "make" | "twice", "args",
    "kwargs"}) call the toy module, with toy:COUNT as recorded state when ``state``:
    {"calls": [...], "skipped": n}."""
    if not isinstance(steps, list) or not all(isinstance(s, dict) for s in steps):
        raise TypeError("steps are objects")
    count = [0]
    calls: list[dict[str, Any]] = []
    skipped = 0
    for s in steps:
        name = s.get("fn")
        args, kwargs = list(s.get("args", [])), dict(s.get("kwargs", {}))
        if name not in _TARGET:
            raise ValueError("an unknown toy function")
        before = {"toy:COUNT": [count[0]]} if state else None
        try:
            if name == "f":
                if not 1 <= len(args) + len(kwargs) <= 2 or set(kwargs) - {"x", "y"} or \
                        (args and "x" in kwargs):
                    raise TypeError("f(x, y=0)")
                x = args[0] if args else kwargs["x"]
                y = args[1] if len(args) > 1 else kwargs.get("y", 0)
                result = _toy_f(x, y, count)
            elif name == "make":
                if len(args) != 1 or kwargs:
                    raise TypeError("make(x)")
                result = ["Box", args[0]]
            else:
                if len(args) != 1 or kwargs:
                    raise TypeError("twice(x)")
                result = args[0] * 2
                if isinstance(args[0], dict | type(None)):
                    raise TypeError("unsupported operand")
        except (KeyError, TypeError) as exc:
            calls.append({"fn": _TARGET[name], "args": args, "kwargs": kwargs, "result": None,
                          "error": type(exc).__name__, "state": before})
            continue
        if result is _UNRECORDABLE:
            skipped += 1
            continue
        calls.append({"fn": _TARGET[name], "args": args, "kwargs": kwargs, "result": result,
                      "error": None, "state": before})
    return {"calls": calls, "skipped": skipped}


def roundtrip(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A tape saved with save_tape and read back with load_tape: the same calls, each with
    every field."""
    text = "".join(json.dumps(c) + "\n" for c in calls)
    return parse_tape(text)


# --- the scrubbed environment and command prefixes --------------------------------------------
#
# runner.py: "A fresh environment: the allowlisted host variables, the host variables named
# in `keep`, then `extra`. Names that look like secrets are dropped from all three." The
# allowlist is runner.ENV_ALLOWLIST. A PrefixRunner "puts a command in front of" the argv; a
# prefix given as one string is split like a shell would (shlex), and an empty one is an
# error.

ENV_ALLOWLIST = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "TMPDIR", "TEMP", "TMP",
                 "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "TZ",
                 "SYSTEMROOT", "COMSPEC", "PATHEXT", "WINDIR")


def scrubbed(host: dict[str, str], extra: dict[str, Any], keep: list[str]) -> dict[str, str]:
    """The environment a port gets when the host's is ``host``."""
    if not isinstance(host, dict) or not isinstance(extra, dict) or not isinstance(keep, list):
        raise TypeError("host and extra are objects, keep a list")
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in host.items()):
        raise TypeError("a host environment holds text")
    if not all(isinstance(k, str) for k in [*keep, *extra]):
        raise TypeError("variable names are text")
    if any(not k or "=" in k or "\0" in k or "\0" in v for k, v in host.items()):
        raise ValueError("not a name an environment can hold")
    env: dict[str, str] = {}
    for name in (*ENV_ALLOWLIST, *keep):
        if name in host and not is_sensitive(name):
            env[name] = host[name]
    for name, value in extra.items():
        if not is_sensitive(name):
            env[name] = str(value)
    return env


def wrap(prefix: Any, argv: list[str]) -> list[str]:
    """The argv a PrefixRunner starts."""
    import shlex

    words = shlex.split(prefix) if isinstance(prefix, str) else list(prefix)
    if not words:
        raise ValueError("an empty prefix")
    return [*words, *argv]
