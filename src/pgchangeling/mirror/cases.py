"""Mirror cases and the TOML case-file format.

A case file has an optional ``[defaults]`` table, any number of ``[[case]]`` tables and any
number of ``[[sweep]]`` tables::

    [defaults]
    path = "/v1/completions"
    json = { model = "{model}", prompt = "Hello", temperature = 0 }

    [[case]]
    name = "too-long"
    json = { max_tokens = 100000 }
    expect = { status = 400, error_type = "BadRequestError" }
    normalize = ["choices[*].logprobs"]

    [[sweep]]
    name = "max-tokens"
    param = "max_tokens"            # dotted for nested fields
    values = [0, 1, 512, 513]       # one case per value, named max-tokens-0, ...

Defaults fill keys a case does not set; ``json`` bodies merge, the case winning. The string
``{model}`` anywhere in a body is replaced with the served model name at run time.
"""

from __future__ import annotations

import copy
import json
import tomllib
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from pgchangeling.mirror.normalize import parse_path

METHODS = frozenset({"GET", "POST"})
MODEL_PLACEHOLDER = "{model}"


class Expectation(BaseModel):
    """What an external spec says the response must be. Checked against every side."""

    model_config = ConfigDict(extra="forbid")

    status: int | None = None
    error_type: str | None = None
    # Strings no generated text may contain, e.g. the prompt itself (a prompt leak).
    text_excludes: list[str] = Field(default_factory=list)


class MirrorCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    method: str = "POST"
    path: str
    body: dict[str, Any] = Field(default_factory=dict)
    stream: bool = False
    tags: list[str] = Field(default_factory=list)
    expect: Expectation | None = None
    normalize: list[str] = Field(default_factory=list)  # extra JSON paths to drop
    exact_error_message: bool = False

    @field_validator("method")
    @classmethod
    def _method(cls, v: str) -> str:
        v = v.upper()
        if v not in METHODS:
            raise ValueError(f"method must be one of {sorted(METHODS)}, got {v!r}")
        return v

    @field_validator("path")
    @classmethod
    def _path(cls, v: str) -> str:
        if not v.startswith("/") or v.startswith("//") or "://" in v or any(
            c.isspace() for c in v
        ):
            raise ValueError(f"path must be a plain absolute path like /v1/completions: {v!r}")
        return v

    @field_validator("normalize")
    @classmethod
    def _normalize(cls, v: list[str]) -> list[str]:
        for p in v:
            parse_path(p)
        return v

    def render_body(self, model: str) -> dict[str, Any]:
        """The request body with ``{model}`` substituted. The case itself is not changed."""
        return _substitute(copy.deepcopy(self.body), model)  # type: ignore[no-any-return]


def _substitute(obj: Any, model: str) -> Any:
    if isinstance(obj, str):
        return obj.replace(MODEL_PLACEHOLDER, model)
    if isinstance(obj, dict):
        return {k: _substitute(v, model) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_substitute(v, model) for v in obj]
    return obj


def _value_label(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value)


def _set_dotted(body: dict[str, Any], param: str, value: Any) -> None:
    keys = param.split(".")
    if any(not k for k in keys):
        raise ValueError(f"bad sweep param {param!r}")
    target = body
    for key in keys[:-1]:
        nxt = target.setdefault(key, {})
        if not isinstance(nxt, dict):
            raise ValueError(f"sweep param {param!r} crosses a non-table value")
        target = nxt
    target[keys[-1]] = copy.deepcopy(value)


def _with_defaults(raw: dict[str, Any], defaults: dict[str, Any]) -> dict[str, Any]:
    if "body" in raw or "body" in defaults:
        raise ValueError("the request body key is `json`, not `body`")
    merged = {**copy.deepcopy(defaults), **raw}
    body = {**copy.deepcopy(defaults.get("json", {})), **raw.get("json", {})}
    merged.pop("json", None)
    merged["body"] = body
    return merged


def _case(raw: dict[str, Any], where: str) -> MirrorCase:
    try:
        return MirrorCase.model_validate(raw)
    except ValueError as exc:
        raise ValueError(f"{where}: {exc}") from exc


def parse_cases(text: str) -> list[MirrorCase]:
    """Parse a TOML case file. Raises ValueError on any problem, naming the table."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"case file is not valid TOML: {exc}") from exc
    unknown = set(data) - {"defaults", "case", "sweep"}
    if unknown:
        raise ValueError(f"unknown top-level keys in case file: {sorted(unknown)}")
    defaults = data.get("defaults", {})
    cases: list[MirrorCase] = []
    for i, raw in enumerate(data.get("case", [])):
        cases.append(_case(_with_defaults(raw, defaults), f"case #{i + 1}"))
    for i, raw in enumerate(data.get("sweep", [])):
        where = f"sweep #{i + 1}"
        raw = dict(raw)
        param = raw.pop("param", None)
        values = raw.pop("values", None)
        if not isinstance(param, str) or not param:
            raise ValueError(f"{where}: needs param = \"<field>\"")
        if not isinstance(values, list) or not values:
            raise ValueError(f"{where}: needs a non-empty values list")
        base = _with_defaults(raw, defaults)
        name = base.get("name", param)
        for value in values:
            one = copy.deepcopy(base)
            _set_dotted(one["body"], param, value)
            one["name"] = f"{name}-{_value_label(value)}"
            one["tags"] = [*one.get("tags", []), f"sweep:{param}"]
            cases.append(_case(one, where))
    seen: set[str] = set()
    for c in cases:
        if c.name in seen:
            raise ValueError(f"duplicate case name {c.name!r}")
        seen.add(c.name)
    return cases


def load_cases(path: str | Path) -> list[MirrorCase]:
    """Load cases from a TOML file. See the module docstring for the format."""
    return parse_cases(Path(path).read_text(encoding="utf-8"))
