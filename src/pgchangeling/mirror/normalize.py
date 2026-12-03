"""Normalization: remove differences between outputs that do not matter before comparing.

Every rule that changed something is recorded, so a reviewer can check that nothing real was
hidden. The defaults:

* ids (``id``, ``request_id``) become positional placeholders ``<id:N>``, numbered by first
  appearance, so two fields that share an id still compare equal;
* ``created`` and ``created_at`` become ``<ts>``;
* ``system_fingerprint`` is dropped, and so are timing fields inside ``usage``;
* error ``message`` text becomes ``<message>`` (an empty or absent message stays as it is,
  so whether a message exists is still compared);
* floats are rounded to 4 decimals and object keys are sorted.

Case rules add JSON paths to drop: dotted keys with ``[N]`` for one list index and ``[*]``
for every element, for example ``choices[*].logprobs``.
"""

from __future__ import annotations

import re
from typing import Any

ID_KEYS = frozenset({"id", "request_id", "x_request_id"})
TS_KEYS = frozenset({"created", "created_at"})
DROP_KEYS = frozenset({"system_fingerprint"})
TIMING_KEY = re.compile(r"(time|latency|duration|_ms$|_us$|_ns$|_seconds?$)")
FLOAT_DIGITS = 4

PathPart = str | int
_PART = re.compile(r"([^.\[\]]+)|\[(\*|\d+)\]")


def parse_path(path: str) -> list[PathPart]:
    """Parse ``a.b[0][*].c`` into ``["a", "b", 0, "*", "c"]``. Raises ValueError if malformed."""
    parts: list[PathPart] = []
    pos = 0
    expect_key = True
    while pos < len(path):
        if path[pos] == "." and not expect_key and parts:
            pos += 1
            expect_key = True
            if pos == len(path):
                break
            continue
        m = _PART.match(path, pos)
        if m is None or (m.group(1) is not None and not expect_key):
            raise ValueError(f"bad normalize path {path!r} at offset {pos}")
        if m.group(1) is not None:
            parts.append(m.group(1))
        else:
            if not parts:
                raise ValueError(f"bad normalize path {path!r}: index without a key")
            idx = m.group(2)
            parts.append("*" if idx == "*" else int(idx))
        pos = m.end()
        expect_key = False
    if not parts or expect_key:
        raise ValueError(f"bad normalize path {path!r}")
    return parts


def _drop_path(obj: Any, parts: list[PathPart]) -> bool:
    """Remove the value at ``parts`` from ``obj`` in place. Returns True if anything went."""
    head, rest = parts[0], parts[1:]
    if isinstance(head, str) and head != "*":
        if not isinstance(obj, dict) or head not in obj:
            return False
        if not rest:
            del obj[head]
            return True
        return _drop_path(obj[head], rest)
    if not isinstance(obj, list):
        return False
    indices: list[int]
    if isinstance(head, int):
        indices = [head] if 0 <= head < len(obj) else []
    else:
        indices = list(range(len(obj)))
    if not rest:
        for i in sorted(indices, reverse=True):
            del obj[i]
        return bool(indices)
    hit = False
    for i in indices:
        hit = _drop_path(obj[i], rest) or hit
    return hit


class _Normalizer:
    def __init__(self, exact_error_message: bool) -> None:
        self.exact_error_message = exact_error_message
        self.ids: dict[str, int] = {}
        self.rules: set[str] = set()

    def _placeholder(self, value: str) -> str:
        n = self.ids.setdefault(value, len(self.ids))
        return f"<id:{n}>"

    def walk(self, obj: Any, path: str, parent_key: str | None) -> Any:
        if isinstance(obj, dict):
            is_error = parent_key == "error" or obj.get("object") == "error"
            out: dict[str, Any] = {}
            for key in sorted(obj):
                value = obj[key]
                sub = f"{path}.{key}" if path else key
                generic = re.sub(r"\[\d+\]", "[*]", sub)
                if key in DROP_KEYS:
                    self.rules.add(f"drop {generic}")
                    continue
                if value is None:
                    # `"x": null` and a missing "x" mean the same to a client.
                    self.rules.add(f"null as absent {generic}")
                    continue
                if parent_key == "usage" and TIMING_KEY.search(key):
                    self.rules.add(f"drop {generic}")
                    continue
                if key in ID_KEYS and isinstance(value, str):
                    self.rules.add(f"placeholder {generic}")
                    out[key] = self._placeholder(value)
                    continue
                if key in TS_KEYS and isinstance(value, int | float | str) and value != "":
                    self.rules.add(f"timestamp {generic}")
                    out[key] = "<ts>"
                    continue
                if (is_error and key == "message" and isinstance(value, str) and value
                        and not self.exact_error_message):
                    self.rules.add(f"error text {generic}")
                    out[key] = "<message>"
                    continue
                out[key] = self.walk(value, sub, key)
            return out
        if isinstance(obj, list):
            return [self.walk(v, f"{path}[{i}]", parent_key) for i, v in enumerate(obj)]
        if isinstance(obj, float):
            return round(obj, FLOAT_DIGITS)
        return obj


class Normalizer:
    """Normalize several documents of one outcome with a shared id-placeholder table."""

    def __init__(self, drop: list[str] | None = None, *, exact_error_message: bool = False):
        self._drop = [(p, parse_path(p)) for p in (drop or [])]
        self._inner = _Normalizer(exact_error_message)

    @property
    def rules(self) -> list[str]:
        return sorted(self._inner.rules)

    def __call__(self, obj: Any) -> Any:
        out = self._inner.walk(obj, "", None)
        for raw, parts in self._drop:
            if _drop_path(out, parts):
                self._inner.rules.add(f"drop {raw}")
        return out


def normalize_json(
    obj: Any, drop: list[str] | None = None, *, exact_error_message: bool = False
) -> tuple[Any, list[str]]:
    """Normalize one JSON document. Returns the new document and the rules that fired."""
    norm = Normalizer(drop, exact_error_message=exact_error_message)
    out = norm(obj)
    return out, norm.rules
