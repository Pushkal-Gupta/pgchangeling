"""Fresh-input spec for humanize 4.17.0, the ten functions pgchangeling-humanize-go ports.

Written from humanize's documentation and the adapter protocol only. Reference: the
Python the port's README names (3.12.3).
"""

from __future__ import annotations

import random
from typing import Any

from pgchangeling.fresh import Fn
from pgchangeling.probes import random_value

NUM = "int|float|numstr"
FORMATS = ["%.1f", "%.3f", "%.0f", "%d", "%s", "%e", "%.2e", "%r", "%5.1f", "%%"]


def value(rng: random.Random) -> Any:
    return random_value(NUM, rng)


def simple(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    return [value(rng)], {}


def ordinal(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    kw = {"gender": rng.choice(["male", "female", "other"])} if rng.random() < 0.4 else {}
    return [value(rng)], kw


def intcomma(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    kw = {"ndigits": rng.choice([None, 0, 1, 2, 5])} if rng.random() < 0.4 else {}
    return [value(rng)], kw


def intword(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    kw = {"format": rng.choice(FORMATS)} if rng.random() < 0.3 else {}
    return [value(rng)], kw


def scientific(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    kw = {"precision": rng.randint(0, 8)} if rng.random() < 0.4 else {}
    return [value(rng)], kw


def clamp(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    kw: dict[str, Any] = {}
    if rng.random() < 0.5:
        kw["floor"] = rng.uniform(-100, 100)
    if rng.random() < 0.5:
        kw["ceil"] = rng.uniform(-100, 100)
    if rng.random() < 0.3:
        kw["format"] = rng.choice(["{:}", "{:.2f}", "{:,}", "{:.0%}"])
    return [rng.choice([rng.uniform(-200, 200), rng.randint(-200, 200)])], kw


def metric(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    kw: dict[str, Any] = {}
    if rng.random() < 0.4:
        kw["unit"] = rng.choice(["", "V", "m", "Hz", "B"])
    if rng.random() < 0.4:
        kw["precision"] = rng.randint(1, 6)
    return [rng.choice([rng.uniform(-1, 1) * 10.0 ** rng.randint(-30, 30),
                        rng.randint(-10**9, 10**9)])], kw


def naturalsize(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    kw: dict[str, Any] = {}
    if rng.random() < 0.4:
        kw["binary"] = rng.random() < 0.5
    if rng.random() < 0.3:
        kw["gnu"] = rng.random() < 0.5
    if rng.random() < 0.3:
        kw["format"] = rng.choice(FORMATS[:4])
    return [value(rng)], kw


def natural_list(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    return [[random_value("int|str|float", rng) for _ in range(rng.randint(0, 5))]], {}


FUNCTIONS = [
    Fn("humanize:ordinal", params=[NUM], kwargs={"gender": "str"}, gen=ordinal,
       base=([1], {})),
    Fn("humanize:intcomma", params=[NUM], gen=intcomma, base=([1234], {})),
    Fn("humanize:intword", params=[NUM], gen=intword, base=([10**6], {})),
    Fn("humanize:apnumber", params=[NUM], gen=simple, base=([3], {})),
    Fn("humanize:fractional", params=[NUM], gen=simple, base=([0.5], {})),
    Fn("humanize:scientific", params=[NUM], gen=scientific, base=([500], {})),
    Fn("humanize:clamp", params=[NUM], gen=clamp, base=([0.5], {"floor": 0.01})),
    Fn("humanize:metric", params=["int|float"], gen=metric, base=([1500], {})),
    Fn("humanize:naturalsize", params=[NUM], gen=naturalsize, base=([3000], {})),
    Fn("humanize:natural_list", params=["list"], gen=natural_list,
       base=([["a", "b", "c"]], {})),
]
