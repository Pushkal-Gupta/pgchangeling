"""Fresh-input spec for packaging 26.4's version and specifier API (pgchangeling-pep440-rs).

The port's adapter answers the JSON wrappers in the port's `fuzz/pep440.py` (packaging
works with objects; a tape holds JSON), so set PEP440_WRAPPERS to that directory. The
inputs are written from PEP 440 and packaging's documentation only. Reference: the
Python the port's README names (3.14.7).
"""

from __future__ import annotations

import os
import random
import sys
from typing import Any

from pgchangeling.fresh import Fn
from pgchangeling.probes import random_text

sys.path.insert(0, os.environ["PEP440_WRAPPERS"])

PRE = ["a", "b", "rc", "alpha", "beta", "c", "pre", "preview", "A", "RC"]
OPS = ["==", "!=", "<=", ">=", "<", ">", "~=", "===", "==", "!="]


def version(rng: random.Random) -> str:
    if rng.random() < 0.07:
        return random_text(rng, 12)
    sep = rng.choice([".", ".", ".", "-", "_", ""])
    v = rng.choice(["", "", "", "v", "V"])
    if rng.random() < 0.1:
        v += f"{rng.randint(0, 3)}!"
    v += ".".join(str(rng.randint(0, 30)) for _ in range(rng.randint(1, 4)))
    if rng.random() < 0.3:
        v += sep + rng.choice(PRE) + rng.choice(["", str(rng.randint(0, 9))])
    if rng.random() < 0.2:
        v += rng.choice([".post", "-post", "post", "-", ".rev", "r"]) + str(rng.randint(0, 9))
    if rng.random() < 0.2:
        v += rng.choice([".dev", "dev", "-dev"]) + rng.choice(["", str(rng.randint(0, 9))])
    if rng.random() < 0.15:
        v += "+" + rng.choice(["local", "ubuntu.1", "abc-1_2", "1.2"])
    return v


def spec(rng: random.Random) -> str:
    op = rng.choice(OPS)
    v = version(rng)
    if op in ("==", "!=") and rng.random() < 0.3:
        v = ".".join(v.split(".")[:2]) + ".*"
    return op + rng.choice(["", " "]) + v


def specset(rng: random.Random) -> str:
    return ",".join(spec(rng) for _ in range(rng.randint(0, 3)))


def tri(rng: random.Random) -> Any:
    return rng.choice([None, True, False])


FUNCTIONS = [
    Fn("pep440:version", params=["str"], gen=lambda r: ([version(r)], {}),
       base=(["1.2.3rc1.post2.dev3+abc"], {})),
    Fn("pep440:compare", params=["str", "str"],
       gen=lambda r: ([version(r), version(r)], {}), base=(["1.0", "1.0.0"], {})),
    Fn("pep440:sort", params=["list"],
       gen=lambda r: ([[version(r) for _ in range(r.randint(0, 6))]], {}),
       base=([["1.0", "1.0a1"]], {}), sweep=lambda ch: [([["1." + ch, "1.0"]], {})]),
    Fn("pep440:specifier", params=["str"], kwargs={"prereleases": "bool|none"},
       gen=lambda r: ([spec(r)], {"prereleases": tri(r)}), base=([">=1.0"], {})),
    Fn("pep440:specifier_contains", params=["str", "str"],
       kwargs={"prereleases": "bool|none", "spec_prereleases": "bool|none"},
       gen=lambda r: ([spec(r), version(r)], {"prereleases": tri(r)}),
       base=([">=1.0", "1.5"], {})),
    Fn("pep440:specifier_filter", params=["str", "list"],
       gen=lambda r: ([spec(r), [version(r) for _ in range(r.randint(0, 5))]], {}),
       base=([">=1.0", ["0.9", "1.1"]], {}), sweep=lambda ch: []),
    Fn("pep440:specifier_set", params=["str"], kwargs={"prereleases": "bool|none"},
       gen=lambda r: ([specset(r)], {}), base=([">=1.0,<2"], {})),
    Fn("pep440:specifier_set_contains", params=["str", "str"],
       kwargs={"prereleases": "bool|none", "installed": "bool|none",
               "set_prereleases": "bool|none"},
       gen=lambda r: ([specset(r), version(r)], {"installed": tri(r)}),
       base=([">=1.0,<2", "1.5"], {})),
    Fn("pep440:specifier_set_filter", params=["str", "list"],
       gen=lambda r: ([specset(r), [version(r) for _ in range(r.randint(0, 5))]], {}),
       base=([">=1.0,<2", ["0.9", "1.1"]], {}), sweep=lambda ch: []),
]
