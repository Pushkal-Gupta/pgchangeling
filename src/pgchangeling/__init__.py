"""PGchangeling: prove a port to another language behaves like the original.

Tests passing is not enough for a port. A suite covers the paths someone thought of; real
calls cover the paths that happen. So the proof is shadowing:

1. `Recorder` wraps chosen functions of the old code (`module:qualname`) while real work
   runs, and keeps each call's arguments and its result or exception type, as JSON. Calls
   whose values do not survive JSON are skipped and counted, never guessed.
2. The tape is replayed on the new implementation through an `Adapter`: any program that
   reads one JSON request per line on stdin (`{"fn", "args", "kwargs"}`) and answers one
   JSON line (`{"result": ...}`, `{"error": "TypeName"}` or `{"unsupported": true}`). The
   new code can be Rust, Go or anything else.
3. Mismatches are compared with a float tolerance and grouped by function and kind, biggest
   group first, so each group becomes one task, with the failing calls as its test. The
   match rate over time is the port's progress line.

What makes a mismatch acceptable is a person's call: a stub that makes outputs match
without doing the work is not a fix.
"""

from __future__ import annotations

import functools
import importlib
import json
import math
import os
import queue
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, nullcontext, suppress
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from pgchangeling.runner import PlainRunner, Runner, scrubbed_env

REL_TOL, ABS_TOL = 1e-9, 1e-12


class Call(BaseModel):
    fn: str
    args: list[Any] = Field(default_factory=list)
    kwargs: dict[str, Any] = Field(default_factory=dict)
    result: Any = None
    error: str | None = None
    # Named module globals (`module:NAME`) as they stood when the call was made; a set is
    # kept as a sorted list. None when the tape records no state.
    state: dict[str, Any] | None = None


class Result(BaseModel):
    call: Call
    ok: bool
    kind: str  # match | value | error | unsupported | crash | protocol
    got: Any = None
    got_error: str | None = None
    detail: str = ""


class Cluster(BaseModel):
    fn: str
    kind: str
    summary: str
    results: list[Result]


# --- recording ------------------------------------------------------------------------------

def _faithful(value: Any) -> None:
    """Raise TypeError unless `value` comes back from JSON as the same types: a tuple would
    come back a list, a non-string dict key a string, and a subclass (an IntEnum, a str
    subclass) its base type, so a call recorded with them may not give the recorded result
    when it is made again (`intcomma((1, 2))` is "(1, 2)", `intcomma([1, 2])` "[1, 2]")."""
    stack = [value]
    while stack:
        item = stack.pop()
        kind = type(item)
        if item is None or kind in (str, int, float, bool):
            continue
        if kind is list:
            stack.extend(item)
        elif kind is dict:
            for key, val in item.items():
                if type(key) is not str:
                    raise TypeError(f"a {type(key).__name__} dict key comes back a string")
                stack.append(val)
        else:
            raise TypeError(f"a {kind.__name__} does not come back from JSON as itself")


def _plain(value: Any, *, faithful: bool = False) -> Any:
    """`value` through a JSON round trip, or raise TypeError or ValueError. Text that cannot
    be written as UTF-8 (a lone surrogate) is refused here, before it can break the tape.
    With `faithful`, a value whose types would change on the way (see `_faithful`) is
    refused too; arguments are recorded that way. Too deep for JSON is a ValueError."""
    if faithful:
        _faithful(value)
    try:
        text = json.dumps(value, allow_nan=False, ensure_ascii=False)
    except RecursionError as exc:
        raise ValueError("too deeply nested for JSON") from exc
    text.encode("utf-8")  # UnicodeEncodeError is a ValueError
    try:
        return json.loads(text)
    except RecursionError as exc:
        raise ValueError("too deeply nested for JSON") from exc


def _state_value(value: Any) -> Any:
    """A global's value for the tape: sets and frozensets as sorted lists."""
    if isinstance(value, set | frozenset):
        return _plain(sorted(value, key=repr))
    return _plain(value)


def _resolve(target: str) -> tuple[Any, str, Callable[..., Any]]:
    module_name, _, qual = target.partition(":")
    if not qual:
        raise ValueError(f"{target!r}: expected module:qualname")
    owner: Any = importlib.import_module(module_name)
    *parents, name = qual.split(".")
    for p in parents:
        owner = getattr(owner, p)
    return owner, name, getattr(owner, name)


class Recorder:
    """Record calls to `targets` inside the `with` block. Only the outermost recorded call
    on a thread is kept, so a target that calls another target is one call, not two.

    `around`, when given, makes a context manager that each recorded (outermost) call runs
    inside; the coverage probe uses it. It never changes what the tape holds."""

    def __init__(self, targets: Sequence[str], *, state: Sequence[str] = (),
                 around: Callable[[], AbstractContextManager[Any]] | None = None) -> None:
        self.targets = list(targets)
        self.state_names = list(state)
        self._around = around or nullcontext
        self.calls: list[Call] = []
        self.skipped = 0
        self._saved: list[tuple[Any, str, Any]] = []
        self._depth = threading.local()
        self._lock = threading.Lock()

    def _wrap(self, target: str, fn: Callable[..., Any], *,
              skip_first: bool = False) -> Callable[..., Any]:
        """`skip_first`: the wrapped function is a classmethod's, whose first argument is
        the class; it is passed on but not recorded."""
        rec = self

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            depth = getattr(rec._depth, "n", 0)
            rec._depth.n = depth + 1
            try:
                if depth:
                    return fn(*args, **kwargs)
                try:
                    a = _plain(list(args[1:] if skip_first else args), faithful=True)
                    k = _plain(kwargs, faithful=True)
                except (TypeError, ValueError):
                    a = k = None
                before = rec._snapshot()  # the state the call starts from
                try:
                    with rec._around():
                        out = fn(*args, **kwargs)
                except Exception as exc:
                    rec._keep(target, a, k, error=type(exc).__name__, state=before)
                    raise
                try:
                    res = _plain(out)
                except (TypeError, ValueError):
                    a = None
                    res = None
                rec._keep(target, a, k, result=res, state=before)
                return out
            finally:
                rec._depth.n = depth

        return wrapper

    def _keep(self, target: str, args: Any, kwargs: Any, *, result: Any = None,
              error: str | None = None, state: dict[str, Any] | None = None) -> None:
        with self._lock:
            if args is None or kwargs is None:
                self.skipped += 1
                return
            self.calls.append(Call(fn=target, args=args, kwargs=kwargs, result=result,
                                   error=error, state=state))

    def _snapshot(self) -> dict[str, Any] | None:
        if not self.state_names:
            return None
        out: dict[str, Any] = {}
        for name in self.state_names:
            owner, attr, _ = _resolve(name) if ":" in name else (None, name, None)
            try:
                out[name] = _state_value(getattr(owner, attr))
            except (TypeError, ValueError, AttributeError):
                out[name] = None
        return out

    def __enter__(self) -> Recorder:
        for t in self.targets:
            owner, name, fn = _resolve(t)
            raw = vars(owner).get(name) if isinstance(owner, type) else None
            if isinstance(raw, classmethod):
                # Wrap the function, not the bound method, so W.name() still gets W.
                self._saved.append((owner, name, raw))
                setattr(owner, name, classmethod(self._wrap(t, raw.__func__,
                                                            skip_first=True)))
            elif isinstance(raw, staticmethod):
                self._saved.append((owner, name, raw))
                setattr(owner, name, staticmethod(self._wrap(t, raw.__func__)))
            else:
                self._saved.append((owner, name, fn))
                setattr(owner, name, self._wrap(t, fn))
        return self

    def __exit__(self, *exc: object) -> None:
        for owner, name, fn in reversed(self._saved):
            setattr(owner, name, fn)
        self._saved.clear()


def save_tape(path: Path | str, calls: Sequence[Call]) -> None:
    Path(path).write_text("".join(c.model_dump_json() + "\n" for c in calls), encoding="utf-8")


def load_tape(path: Path | str) -> list[Call]:
    # Split on "\n" only: str.splitlines also breaks on U+0085, U+2028 and U+2029, which a
    # recorded string may hold raw inside its JSON.
    return [Call.model_validate_json(line)
            for line in Path(path).read_text(encoding="utf-8").split("\n") if line.strip()]


# --- replay ---------------------------------------------------------------------------------

class Adapter:
    """The new implementation, as a long-running JSON-lines process.

    It starts through `runner` (default: a plain subprocess) with a scrubbed environment:
    the host variables in `runner.ENV_ALLOWLIST`, those named in `keep_env`, then `env`.
    The plain runner does not isolate the program; see `runner.py`.
    """

    def __init__(self, argv: Sequence[str], *, cwd: Path | str | None = None,
                 timeout_s: float = 30.0, runner: Runner | None = None,
                 env: dict[str, str] | None = None, keep_env: Sequence[str] = ()) -> None:
        self.argv, self.cwd, self.timeout_s = list(argv), cwd, timeout_s
        self.runner: Runner = runner or PlainRunner()
        self.env = dict(env or {})
        self.keep_env = list(keep_env)

    def start(self) -> subprocess.Popen[str]:
        # Its own process group, so a timeout kills what it started too (a port run through
        # `sh -c`, `cargo run` or `npm` is several processes). Undecodable output becomes
        # U+FFFD and then a protocol error, not a silent stall.
        return subprocess.Popen(self.runner.wrap(self.argv), cwd=self.cwd,
                                env=scrubbed_env(self.env, self.keep_env),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                                errors="replace", bufsize=1,
                                start_new_session=os.name == "posix")


def _kill(proc: subprocess.Popen[str]) -> None:
    """Kill the adapter and everything in its process group."""
    if os.name == "posix":
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
    if proc.poll() is None:
        proc.kill()


def _close(a: Any, b: Any, path: str = "$") -> str | None:
    """None when equal (floats within tolerance), else where they first differ."""
    if isinstance(a, bool) or isinstance(b, bool):
        return None if a is b or (a == b and type(a) is type(b)) else path
    if isinstance(a, int) and isinstance(b, int):
        return None if a == b else path  # exactly: past 2**53 a float would blur them
    if isinstance(a, int | float) and isinstance(b, int | float):
        try:
            return None if math.isclose(a, b, rel_tol=REL_TOL, abs_tol=ABS_TOL) else path
        except OverflowError:  # an int too big for a float cannot equal a float
            return path
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b)):
            if key not in a or key not in b:
                return f"{path}.{key}"
            where = _close(a[key], b[key], f"{path}.{key}")
            if where:
                return where
        return None
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return f"{path}[len]"
        for i, (x, y) in enumerate(zip(a, b, strict=True)):
            where = _close(x, y, f"{path}[{i}]")
            if where:
                return where
        return None
    return None if a == b else path


def _exact(a: Any, b: Any, path: str = "$") -> str | None:
    """None when `a` and `b` are the same down to the type and the repr of every value
    (an int is not a float, 0.0 is not -0.0, floats agree to the last bit) and the order
    of every dict's keys; else where they first differ."""
    if type(a) is not type(b):
        return path
    if isinstance(a, dict):
        if list(a) != list(b):
            return f"{path}[keys]"
        for key in a:
            where = _exact(a[key], b[key], f"{path}.{key}")
            if where:
                return where
        return None
    if isinstance(a, list):
        if len(a) != len(b):
            return f"{path}[len]"
        for i, (x, y) in enumerate(zip(a, b, strict=True)):
            where = _exact(x, y, f"{path}[{i}]")
            if where:
                return where
        return None
    if isinstance(a, float):
        return None if repr(a) == repr(b) else path
    return None if a == b else path


def _judge(call: Call, answer: dict[str, Any], *, exact: bool = False) -> Result:
    if answer.get("unsupported"):
        return Result(call=call, ok=False, kind="unsupported", detail="not implemented")
    if answer.get("error") is not None:  # {"result": 3, "error": null} is a result
        got_err = str(answer["error"])
        if call.error == got_err:
            return Result(call=call, ok=True, kind="match", got_error=got_err)
        return Result(call=call, ok=False, kind="error", got_error=got_err,
                      detail=f"expected {call.error or 'a result'}, got {got_err}")
    if "result" not in answer:
        return Result(call=call, ok=False, kind="protocol", detail="no result or error")
    got = answer["result"]
    if call.error is not None:
        return Result(call=call, ok=False, kind="error", got=got,
                      detail=f"expected {call.error}, got a result")
    where = _exact(call.result, got) if exact else _close(call.result, got)
    if where is None:
        return Result(call=call, ok=True, kind="match", got=got)
    return Result(call=call, ok=False, kind="value", got=got,
                  detail=f"differs at {where}" + (" (exact)" if exact else ""))


def _request(call: Call) -> str:
    request: dict[str, Any] = {"fn": call.fn, "args": call.args, "kwargs": call.kwargs}
    if call.state is not None:
        request["state"] = call.state
    return json.dumps(request) + "\n"


def replay(tape: Sequence[Call], adapter: Adapter, *, exact: bool = False,
           window: int = 1) -> list[Result]:
    """Send each call to the port and judge its answer. `exact` compares types and reprs
    (see `_exact`) instead of numbers within a tolerance. `window` above 1 keeps up to that
    many requests in flight (the port still answers them one by one, in order), which is
    much faster for a long tape; the results are the same."""
    if window > 1:
        return _replay_pipelined(tape, adapter, exact=exact, window=window)
    proc = adapter.start()
    assert proc.stdin is not None and proc.stdout is not None
    lines: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                lines.put_nowait(line)
        except (OSError, ValueError):
            pass
        finally:
            lines.put_nowait(None)

    def send(text: str) -> bool:
        """Write one request; False when the port does not take it within the timeout (a
        request bigger than the pipe buffer blocks on a port that never reads)."""
        assert proc.stdin is not None
        box: list[BaseException] = []

        def write() -> None:
            assert proc.stdin is not None
            try:
                proc.stdin.write(text)
                proc.stdin.flush()
            except BaseException as exc:  # noqa: BLE001  (reported to the caller)
                box.append(exc)

        t = threading.Thread(target=write, daemon=True)
        t.start()
        t.join(adapter.timeout_s)
        if t.is_alive():
            return False
        if box:
            raise box[0]
        return True

    threading.Thread(target=pump, daemon=True).start()
    out: list[Result] = []
    dead = ""
    try:
        for call in tape:
            if dead:
                out.append(Result(call=call, ok=False, kind="crash", detail=dead))
                continue
            try:
                if not send(_request(call)):
                    raise queue.Empty
                line = lines.get(timeout=adapter.timeout_s)
            except (BrokenPipeError, OSError):
                line = None
            except queue.Empty:
                dead = f"no answer within {adapter.timeout_s:g}s"
                out.append(Result(call=call, ok=False, kind="crash", detail=dead))
                continue
            if line is None:
                dead = f"the implementation exited ({proc.poll()})"
                out.append(Result(call=call, ok=False, kind="crash", detail=dead))
                continue
            try:
                answer = json.loads(line)
            except ValueError:
                out.append(Result(call=call, ok=False, kind="protocol",
                                  detail=f"not JSON: {line[:80]!r}"))
                continue
            out.append(_judge(call, answer if isinstance(answer, dict) else {}, exact=exact))
    finally:
        _kill(proc)
        proc.wait()
    return out


def _replay_pipelined(tape: Sequence[Call], adapter: Adapter, *, exact: bool,
                      window: int) -> list[Result]:
    """`replay` with the requests streamed: a writer thread sends them all (the pipe
    holds back a port that reads slowly) while this thread reads the answers in order. A
    watchdog stops a port that gives no answer for `timeout_s`; a port that exits or stops
    answering fails the call it owed and every call after it, as in `replay`. `window` is
    kept for the signature; the pipe's own buffer bounds what is in flight."""
    del window
    proc = adapter.start()
    assert proc.stdin is not None and proc.stdout is not None
    stop = threading.Event()
    timed_out = threading.Event()
    last = [time.monotonic()]

    def feed() -> None:
        assert proc.stdin is not None
        try:
            for call in tape:
                if stop.is_set():
                    return
                proc.stdin.write(_request(call))
            proc.stdin.flush()
        except (OSError, ValueError):
            pass

    def watch() -> None:
        while not stop.wait(0.2):
            if time.monotonic() - last[0] > adapter.timeout_s:
                timed_out.set()
                _kill(proc)
                return

    writer = threading.Thread(target=feed, daemon=True)
    writer.start()
    threading.Thread(target=watch, daemon=True).start()
    out: list[Result] = []
    dead = ""
    try:
        for call in tape:
            if dead:
                out.append(Result(call=call, ok=False, kind="crash", detail=dead))
                continue
            try:
                line = proc.stdout.readline()
            except (OSError, ValueError):
                line = ""
            last[0] = time.monotonic()
            if not line:
                dead = (f"no answer within {adapter.timeout_s:g}s" if timed_out.is_set()
                        else f"the implementation exited ({proc.wait()})")
                out.append(Result(call=call, ok=False, kind="crash", detail=dead))
                continue
            try:
                answer = json.loads(line)
            except ValueError:
                out.append(Result(call=call, ok=False, kind="protocol",
                                  detail=f"not JSON: {line[:80]!r}"))
                continue
            out.append(_judge(call, answer if isinstance(answer, dict) else {}, exact=exact))
    finally:
        stop.set()
        _kill(proc)
        proc.wait()
        writer.join(timeout=5)
    return out

def match_rate(results: Sequence[Result]) -> float:
    return sum(r.ok for r in results) / len(results) if results else 0.0


def cluster(results: Sequence[Result]) -> list[Cluster]:
    """Failed results grouped by function and kind (and, for errors, the pair of exception
    types; for wrong values, the path where they differ), biggest group first."""
    groups: dict[tuple[str, str, str], list[Result]] = {}
    for r in results:
        if r.ok:
            continue
        sub = (f"{r.call.error or 'result'} -> {r.got_error or 'result'}"
               if r.kind == "error" else r.detail.partition(" at ")[2] if r.kind == "value"
               else "")
        groups.setdefault((r.call.fn, r.kind, sub), []).append(r)
    out = [Cluster(fn=fn, kind=kind,
                   summary=f"{fn}: {kind}" + (f" ({sub})" if sub else "")
                   + f", {len(rs)} call(s)", results=rs)
           for (fn, kind, sub), rs in groups.items()]
    out.sort(key=lambda c: (-len(c.results), c.fn, c.kind))
    return out
