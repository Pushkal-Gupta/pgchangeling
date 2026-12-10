"""Fresh-input spec for pytimeparse 1.1.10 (pgchangeling-timeparse-go).

Written from pytimeparse's documentation and the adapter protocol only. Reference: the
Python the port's README names (3.14.7).
"""

from __future__ import annotations

import random
from typing import Any

from pgchangeling.fresh import Fn
from pgchangeling.probes import random_numstr, random_text

UNITS = ["w", "wk", "weeks", "d", "dy", "days", "h", "hr", "hours", "m", "min", "minutes",
         "mins", "s", "sec", "secs", "seconds", "ms", ""]


def expr(rng: random.Random) -> str:
    k = rng.random()
    if k < 0.15:
        return random_text(rng, 16)
    if k < 0.3:
        parts = [str(rng.randint(0, 99)) for _ in range(rng.randint(1, 3))]
        return rng.choice(["", "-", "+"]) + ":".join(parts) + rng.choice(["", ".5", ".25"])
    out = []
    for _ in range(rng.randint(1, 4)):
        n = random_numstr(rng).strip() if rng.random() < 0.3 else str(
            round(rng.uniform(0, 100), rng.randint(0, 3)))
        out.append(n + rng.choice(["", " "]) + rng.choice(UNITS))
    sep = rng.choice([" ", ", ", "", " and "])
    return rng.choice(["", "-", "+"]) + sep.join(out)


def call(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    kw = {"granularity": rng.choice(["seconds", "minutes"])} if rng.random() < 0.3 else {}
    return [expr(rng)], kw


def sweep(ch: str) -> list[tuple[list[Any], dict[str, Any]]]:
    return [([ch + "s"], {}), (["1" + ch + "h"], {})]


FUNCTIONS = [
    Fn("pytimeparse.timeparse:timeparse", params=["str|numstr"],
       kwargs={"granularity": "str"}, gen=call, base=(["1h 2m"], {}), sweep=sweep),
    Fn("pytimeparse:parse", params=["str|numstr"], gen=call, base=(["3 days"], {}),
       sweep=lambda ch: [([ch], {})]),
]
