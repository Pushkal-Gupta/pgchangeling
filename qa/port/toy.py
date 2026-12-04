"""The toy module the record unit records (see qa/oracle/documented.py, recording)."""

from __future__ import annotations

from typing import Any

COUNT = [0]


def f(x: Any, y: Any = 0) -> Any:
    if x == "boom":
        raise KeyError(x)
    if x == "nan":
        return float("nan")
    if x == "surrogate":
        return "\ud800"
    if x == "set":
        return {1, 2}
    if isinstance(x, int) and not isinstance(x, bool) and x < 0:
        return f(-x, y)
    COUNT[0] += 1
    return [x, y]


class Box:
    @classmethod
    def make(cls, x: Any) -> list[Any]:
        return [cls.__name__, x]

    @staticmethod
    def twice(x: Any) -> Any:
        return x * 2
