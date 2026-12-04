"""The per-package test spec, ``qa/spec.toml``.

The spec says what each ported function accepts and how its inputs fall into classes, so
the case generators in :mod:`pgchangeling.qa.black` and :mod:`pgchangeling.qa.gray` can
derive cases without guessing. Every case is run on the Python original (the oracle) and
recorded as a tape; the port must answer the same.

A minimal spec::

    [package]
    name = "slugs-port"            # the package being released (the port)
    version = "0.1.0"
    language = "python"            # python | rust | node | go
    upstream = "slugs"             # the original, and its version
    upstream_version = "0.0.0"
    original_path = "."            # added to sys.path to import the original
    port_cmd = ["python", "port.py"]  # serves the port over the adapter protocol
    port_src = ["port.py"]         # the port's source files (mutation, coverage)
    readme = "README.md"           # examples run against the installed artifact
    log = "LOG.md"                 # defect history read by pattern testing

    [[function]]
    target = "slugs:ratio"         # module:qualname in the original
    source = "slugs.py"            # the original's file that defines it
    risk = { likelihood = 2, impact = 3 }   # each 1 (low) to 3 (high)

      [[function.param]]
      name = "a"
      type = "float"               # str int float bool list dict none any
      min = -1e6
      max = 1e6
      nominal = 6

      [[function.param]]
      name = "b"
      type = "float"
      nominal = 3
        [[function.param.class]]
        name = "zero"
        valid = false
        values = [0, 0.0]

      [[function.rule]]            # a decision-table row
      name = "zero divisor raises"
      when = { b = "zero" }        # param -> class name
      expect = "error:ZeroDivisionError"   # result | error | error:TypeName

      [[function.errorguess]]
      args = [1, "2"]
      why = "a string divisor is a classic mistake in a dynamic port"

    [[usecase]]                    # a call sequence a user would make
    name = "slug a title"
    steps = [{ fn = "slugs:slugify", args = ["My Title"] }]

    [[machine]]                    # a stateful API: states, events, transitions
    name = "counter"
    initial = "zero"
    states = ["zero", "some"]
    reset = { fn = "counter:reset" }
      [[machine.transition]]
      from = "zero"
      event = "inc"
      to = "some"
      call = { fn = "counter:inc" }

    [not_applicable]               # technique id -> the reason, in one sentence or more
    state = "The package's functions keep no state between calls."

A value TOML cannot write (null, an integer past 64 bits) is written as a table with the
single key ``$json``: ``nominal = { "$json" = "null" }``, ``values = [{ "$json" =
"18446744073709551616" }]``.

Tables the release harness does not read itself (``[white]`` for the white-box runner,
``[artifact]`` and ``[security]`` for the gray-box ones) are documented where they are used.
"""

from __future__ import annotations

import json
import math
import tomllib
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

ParamType = Literal["str", "int", "float", "bool", "list", "dict", "none", "any"]
BUG_CLASSES: tuple[str, ...] = ("unicode", "bigint", "float", "regex", "locale")


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class EqClass(_M):
    """An equivalence class: inputs the function should treat alike."""

    name: str
    valid: bool = True
    values: list[Any] = Field(default_factory=list)


class Param(_M):
    name: str
    type: ParamType = "any"
    min: float | None = None
    max: float | None = None
    min_len: int | None = None
    max_len: int | None = None
    choices: list[Any] = Field(default_factory=list)
    nominal: Any = None
    keyword: bool = False  # passed by name, not position
    optional: bool = False  # may be left out (it has a default)
    classes: list[EqClass] = Field(default_factory=list, alias="class")
    boundaries: list[Any] = Field(default_factory=list)


class Step(_M):
    fn: str
    args: list[Any] = Field(default_factory=list)
    kwargs: dict[str, Any] = Field(default_factory=dict)
    expect: str = ""  # optional: result | error | error:TypeName


class Rule(_M):
    name: str
    when: dict[str, str] = Field(default_factory=dict)
    expect: str = "result"


class ErrorGuess(_M):
    args: list[Any] = Field(default_factory=list)
    kwargs: dict[str, Any] = Field(default_factory=dict)
    why: str = ""


class Risk(_M):
    likelihood: int = Field(2, ge=1, le=3)
    impact: int = Field(2, ge=1, le=3)

    @property
    def score(self) -> int:
        return self.likelihood * self.impact

    @property
    def level(self) -> Literal["low", "medium", "high"]:
        s = self.score
        return "high" if s >= 6 else "medium" if s >= 3 else "low"


class Function(_M):
    target: str
    source: str = ""
    port_src: list[str] = Field(default_factory=list)
    risk: Risk = Field(default_factory=lambda: Risk(likelihood=2, impact=2))
    params: list[Param] = Field(default_factory=list, alias="param")
    rules: list[Rule] = Field(default_factory=list, alias="rule")
    errorguesses: list[ErrorGuess] = Field(default_factory=list, alias="errorguess")
    patterns: list[str] | None = None  # bug classes that apply; None: chosen by type

    @property
    def name(self) -> str:
        return self.target.partition(":")[2]


class UseCase(_M):
    name: str
    steps: list[Step]


class Transition(_M):
    source: str = Field(alias="from")
    event: str
    to: str
    call: Step


class Machine(_M):
    name: str
    states: list[str]
    initial: str
    reset: Step | None = None
    transitions: list[Transition] = Field(default_factory=list, alias="transition")


class Pattern(_M):
    """A defect pattern from the package's own history, with the cases that probe it."""

    name: str
    cls: str = Field("", alias="class")
    why: str = ""
    cases: list[Step] = Field(default_factory=list)


class Survivor(_M):
    """A mutant a person has looked at: equivalent or unreachable, and why."""

    where: str
    change: str = ""
    kind: Literal["equivalent", "unreachable"] = Field(alias="class")
    why: str


class Package(_M):
    name: str
    version: str = "0.0.0"
    language: Literal["python", "rust", "node", "go"] = "python"
    upstream: str = ""
    upstream_version: str = ""
    original_path: str = "."
    port_cmd: list[str] = Field(default_factory=list)
    port_src: list[str] = Field(default_factory=list)
    build: str | None = None
    readme: str = "README.md"
    log: str = "LOG.md"
    release_tag: str = ""  # default: the latest tag reachable from HEAD


class Depth(_M):
    """Cases each function must get at each risk level (risk matrix testing)."""

    low: int = 5
    medium: int = 20
    high: int = 50


class Spec(_M):
    package: Package
    functions: list[Function] = Field(default_factory=list, alias="function")
    usecases: list[UseCase] = Field(default_factory=list, alias="usecase")
    machines: list[Machine] = Field(default_factory=list, alias="machine")
    patterns: list[Pattern] = Field(default_factory=list, alias="pattern")
    survivors: list[Survivor] = Field(default_factory=list, alias="survivor")
    not_applicable: dict[str, str] = Field(default_factory=dict)
    depth: Depth = Field(default_factory=Depth)
    artifact: dict[str, Any] = Field(default_factory=dict)
    security: dict[str, Any] = Field(default_factory=dict)
    white: dict[str, Any] = Field(default_factory=dict)
    root: Path = Field(default=Path("."), exclude=True)

    @property
    def targets(self) -> list[str]:
        return [f.target for f in self.functions]

    def function(self, target: str) -> Function | None:
        return next((f for f in self.functions if f.target == target), None)


def json_values(data: Any) -> Any:
    """``data`` with each table that is exactly ``{"$json" = "<text>"}`` replaced by the JSON
    value of the text. TOML has no null and no integer past 64 bits, so a spec writes those
    (and any other JSON value) this way: ``{ "$json" = "null" }``."""
    if isinstance(data, dict):
        if set(data) == {"$json"} and isinstance(data["$json"], str):
            return json.loads(data["$json"])
        return {k: json_values(v) for k, v in data.items()}
    if isinstance(data, list):
        return [json_values(v) for v in data]
    return data


def load_spec(path: Path | str) -> Spec:
    """Read ``qa/spec.toml``. ``root`` is the folder above ``qa/``, or the file's folder."""
    p = Path(path).resolve()
    data = json_values(tomllib.loads(p.read_text(encoding="utf-8")))
    spec = Spec.model_validate(data)
    spec.root = p.parent.parent if p.parent.name == "qa" else p.parent
    return spec


# --- values a param offers -----------------------------------------------------------------

def default_classes(p: Param) -> list[EqClass]:
    """Classes derived from the type and domain, used when the spec declares none."""
    t = p.type
    if p.choices:
        return [EqClass(name="choice", values=list(p.choices))]
    if t in ("int", "float"):
        lo = p.min if p.min is not None else -1000
        hi = p.max if p.max is not None else 1000
        conv = int if t == "int" else float
        mid = conv((lo + hi) / 2) if t == "float" else int((lo + hi) // 2)
        out = [EqClass(name="in range", values=[mid])]
        if p.min is not None:
            out.append(EqClass(name="below min", valid=False, values=[conv(p.min) - 1]))
        if p.max is not None:
            out.append(EqClass(name="above max", valid=False, values=[conv(p.max) + 1]))
        out.append(EqClass(name="not a number", valid=False, values=["7"]))
        return out
    if t == "str":
        return [EqClass(name="empty", values=[""]), EqClass(name="word", values=["word"]),
                EqClass(name="words", values=["two words"]),
                EqClass(name="not text", valid=False, values=[None])]
    if t == "bool":
        return [EqClass(name="true", values=[True]), EqClass(name="false", values=[False])]
    if t == "list":
        return [EqClass(name="empty", values=[[]]), EqClass(name="one", values=[[1]]),
                EqClass(name="many", values=[[1, 2, 3]])]
    if t == "dict":
        return [EqClass(name="empty", values=[{}]), EqClass(name="one", values=[{"k": 1}])]
    if t == "none":
        return [EqClass(name="none", values=[None])]
    return [EqClass(name="any", values=[p.nominal])]


def classes_of(p: Param) -> list[EqClass]:
    return p.classes or default_classes(p)


def nominal(p: Param) -> Any:
    if p.nominal is not None:
        return p.nominal
    for c in classes_of(p):
        if c.valid and c.values:
            return c.values[0]
    return None


def boundaries(p: Param) -> list[Any]:
    """Boundary values: those listed, plus each side of the declared min, max and lengths."""
    out: list[Any] = list(p.boundaries)
    if p.type == "int":
        for edge in (p.min, p.max):
            if edge is not None:
                e = int(edge)
                out += [e - 1, e, e + 1]
    elif p.type == "float":
        for edge in (p.min, p.max):
            if edge is not None:
                f = float(edge)
                out += [math.nextafter(f, -math.inf), f, math.nextafter(f, math.inf)]
    elif p.type in ("str", "list"):
        unit: Any = "a" if p.type == "str" else [0]
        for edge in (p.min_len, p.max_len):
            if edge is not None:
                for n in (edge - 1, edge, edge + 1):
                    if n >= 0:
                        out.append(unit * n)
        if p.min_len is None:
            out += [unit * 0, unit * 1]
    seen: list[Any] = []
    for v in out:
        if not any(v == s and type(v) is type(s) for s in seen):
            seen.append(v)
    return seen


def representatives(p: Param) -> list[Any]:
    """One value per class, first valid then invalid: the levels for pairwise and OAT."""
    out: list[Any] = []
    for c in sorted(classes_of(p), key=lambda c: not c.valid):
        if c.values and not any(c.values[0] == v and type(c.values[0]) is type(v)
                                for v in out):
            out.append(c.values[0])
    return out or [nominal(p)]


def build_call(fn: Function, values: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
    """Positional and keyword arguments for ``fn`` from a name -> value map.

    A param missing from ``values`` takes its nominal value, unless it is optional (then it
    is left out). Keyword params go by name.
    """
    args: list[Any] = []
    kwargs: dict[str, Any] = {}
    gap = False  # a param was left out, so the ones after it must go by name
    for p in fn.params:
        if p.name not in values and p.optional:
            gap = True
            continue
        v = values.get(p.name, nominal(p))
        if p.keyword or gap:
            kwargs[p.name] = v
        else:
            args.append(v)
    return args, kwargs


__all__ = ["BUG_CLASSES", "Depth", "EqClass", "ErrorGuess", "Function", "Machine", "Package",
           "Param", "Pattern", "Risk", "Rule", "Spec", "Step", "Survivor", "Transition",
           "UseCase", "boundaries", "build_call", "classes_of", "default_classes",
           "json_values", "load_spec", "nominal", "representatives"]
