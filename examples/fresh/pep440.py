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


OTHERS = [1, 0, 1.5, None, True, [], {}, "1.0"]


def version_operand(rng: random.Random) -> Any:
    """The other operand of <= and >=: mostly a Version, sometimes another type."""
    return rng.choice(OTHERS) if rng.random() < 0.1 else {"Version": version(rng)}


def spec_operand(rng: random.Random) -> Any:
    """The other operand of Specifier ==: text, a Specifier, or another type."""
    roll = rng.random()
    if roll < 0.1:
        return rng.choice(OTHERS + [{"Version": version(rng)}])
    return spec(rng) if roll < 0.55 else {"Specifier": spec(rng)}


def same_or_other(rng: random.Random) -> list[str]:
    """Two versions, often one spelt two ways so that they compare equal."""
    a = version(rng)
    if rng.random() < 0.5:
        return [a, version(rng)]
    b = a + rng.choice([".0", ".0.0", ""]) if "+" not in a else a.upper()
    return [a, b]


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
    Fn("pep440:specifier_eq", params=["str", "str|dict"],
       gen=lambda r: ([spec(r), spec_operand(r)], {}), base=(["==1.0", "==1.0.0"], {})),
    Fn("pep440:version_le", params=["str", "dict"],
       gen=lambda r: ([version(r), version_operand(r)], {}),
       base=(["1.0", {"Version": "1.0.0"}], {})),
    Fn("pep440:version_ge", params=["str", "dict"],
       gen=lambda r: ([version(r), version_operand(r)], {}),
       base=(["1.0", {"Version": "1.0.0"}], {})),
    Fn("pep440:version_hash", params=["str", "str"], gen=lambda r: (same_or_other(r), {}),
       base=(["1.0", "1.0.0"], {})),
]
