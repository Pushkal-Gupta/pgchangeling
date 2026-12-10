"""Fresh-input spec for python-semver 3 (pgchangeling-semver-ts, TypeScript on Node).

Written from python-semver's documented module functions and the adapter protocol only.
The reference is the Python the port's README names (3.12.3 for the audited build).
"""

from __future__ import annotations

import random
from typing import Any

from pgchangeling.fresh import Fn
from pgchangeling.probes import random_text

ALNUM = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-"


def num(rng: random.Random) -> str:
    k = rng.random()
    if k < 0.6:
        return str(rng.randint(0, 30))
    if k < 0.8:
        return str(rng.randint(0, 10**6))
    if k < 0.9:
        return str(rng.choice([2**53 + 1, 2**64, 10**30]) + rng.randint(-2, 2))
    return "0" + str(rng.randint(0, 99))


def ident(rng: random.Random) -> str:
    if rng.random() < 0.4:
        return num(rng)
    return "".join(rng.choice(ALNUM) for _ in range(rng.randint(1, 8)))


def version(rng: random.Random) -> str:
    v = ".".join(num(rng) for _ in range(3))
    if rng.random() < 0.4:
        v += "-" + ".".join(ident(rng) for _ in range(rng.randint(1, 3)))
    if rng.random() < 0.25:
        v += "+" + ".".join(ident(rng) for _ in range(rng.randint(1, 3)))
    if rng.random() < 0.08:
        v = random_text(rng, 10)
    return v


def one(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    return [version(rng)], {}


def two(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    return [version(rng), version(rng)], {}


def match(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    op = rng.choice(["<", ">", "<=", ">=", "==", "!=", "", "=", "~", "^"])
    return [version(rng), op + version(rng)], {}


def bump_token(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    kw = {"token": rng.choice(["rc", "alpha", "", "build", ident(rng)])} \
        if rng.random() < 0.5 else {}
    return [version(rng)], kw


def fmt(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    args: list[Any] = [rng.randint(0, 50), rng.randint(0, 50), rng.randint(0, 50)]
    if rng.random() < 0.5:
        args.append(ident(rng))
        if rng.random() < 0.5:
            args.append(ident(rng))
    return args, {}


def replace(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    parts = ["major", "minor", "patch", "prerelease", "build"]
    kw = {p: (rng.randint(0, 9) if p in parts[:3] else ident(rng))
          for p in rng.sample(parts, rng.randint(1, 3))}
    return [version(rng)], kw


def compare_sweep(ch: str) -> list[tuple[list[Any], dict[str, Any]]]:
    return [(["1.0.0-0", {"major": 1, "prerelease": ch}], {})]


def format_sweep(ch: str) -> list[tuple[list[Any], dict[str, Any]]]:
    return [([ch, 0, 0], {}), ([1, 0, 0, ch], {})]


V = "str|dict|list"
FUNCTIONS = [
    Fn("semver:compare", params=["str", V], gen=two, sweep=compare_sweep,
       base=(["1.0.0", "1.0.0"], {})),
    Fn("semver:match", params=["str", "str"], gen=match, base=(["1.0.0", ">=1.0.0"], {}),
       sweep=lambda ch: [(["1.0.0", ">=" + ch], {})]),
    Fn("semver:parse", params=["str"], gen=one, base=(["1.2.3-rc.1+b"], {}),
       sweep=lambda ch: [(["1.0.0-" + ch], {})]),
    Fn("semver:Version.is_valid", params=["str"], gen=one, base=(["1.2.3"], {}),
       sweep=lambda ch: [(["1.0.0+" + ch], {})]),
    Fn("semver:bump_major", params=["str"], gen=one, base=(["1.2.3"], {}), sweep=lambda c: []),
    Fn("semver:bump_minor", params=["str"], gen=one, base=(["1.2.3"], {}), sweep=lambda c: []),
    Fn("semver:bump_patch", params=["str"], gen=one, base=(["1.2.3"], {}), sweep=lambda c: []),
    Fn("semver:bump_prerelease", params=["str"], kwargs={"token": "str|none"},
       gen=bump_token, base=(["1.2.3-rc.1"], {}), sweep=lambda c: []),
    Fn("semver:bump_build", params=["str"], kwargs={"token": "str|none"}, gen=bump_token,
       base=(["1.2.3+b.1"], {}), sweep=lambda c: []),
    Fn("semver:finalize_version", params=["str"], gen=one, base=(["1.2.3-rc.1"], {}),
       sweep=lambda c: []),
    Fn("semver:max_ver", params=["str", "str"], gen=two, base=(["1.2.3", "1.2.4"], {}),
       sweep=lambda c: []),
    Fn("semver:min_ver", params=["str", "str"], gen=two, base=(["1.2.3", "1.2.4"], {}),
       sweep=lambda c: []),
    Fn("semver:format_version",
       params=["int|numstr", "int|numstr", "int|numstr", "str|int|dict|list|none",
               "str|int|dict|list|none"],
       gen=fmt, base=([1, 2, 3, "rc.1", "b"], {}), sweep=format_sweep),
    Fn("semver:replace", params=["str"], kwargs={"major": "int|numstr", "prerelease": "str"},
       gen=replace, base=(["1.2.3"], {}), sweep=lambda c: []),
]
