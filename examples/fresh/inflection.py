"""Fresh-input spec for inflection 0.5.1 (pgchangeling-inflection, Rust).

Written from inflection's documentation (its twelve public functions and their parameters)
and the adapter protocol only, not from the port's tape generators. Run it under the
Python the port's README names as the reference:

    pgchangeling fresh examples/fresh/inflection.py -- <port>/pgchangeling-adapter
"""

from __future__ import annotations

import random
from typing import Any

from pgchangeling.fresh import Fn
from pgchangeling.probes import random_text

WORDS = ["person", "man", "woman", "cow", "octopus", "virus", "matrix", "vertex", "index",
         "quiz", "ox", "mouse", "bus", "alias", "status", "sheep", "fish", "news", "analysis",
         "axis", "series", "movie", "hive", "potato", "child", "half", "wife", "datum",
         "zombie", "human", "move", "equipment", "information", "query", "day", "database",
         "HTMLParser", "ApplicationController", "SSLError", "x-men", "raw_scaled_scorer",
         "egg_and_ham", "fancyCategory", "author_id", "_id", "Donald E. Knuth", "o'neil"]


def word(rng: random.Random) -> str:
    k = rng.random()
    if k < 0.4:
        w = rng.choice(WORDS)
        return w.upper() if rng.random() < 0.2 else w
    if k < 0.7:
        return " ".join(rng.choice(WORDS) for _ in range(rng.randint(1, 3)))
    return random_text(rng, 16)


def one(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    return [word(rng)], {}


def number(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    k = rng.random()
    if k < 0.5:
        return [rng.randint(-10**6, 10**6)], {}
    if k < 0.7:
        return [str(rng.randint(-10**30, 10**30))], {}
    if k < 0.85:
        return [rng.uniform(-1e6, 1e6)], {}
    return [random_text(rng, 6)], {}


def camel(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    kw = {"uppercase_first_letter": rng.random() < 0.5} if rng.random() < 0.5 else {}
    return [word(rng)], kw


def param(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    sep = rng.choice(["-", "_", "", " ", "--", ".", "+", random_text(rng, 3)])
    return [word(rng), sep] if rng.random() < 0.5 else [word(rng)], {}


TEXT = ["dasherize", "humanize", "pluralize", "singularize", "tableize", "titleize",
        "transliterate", "underscore"]

FUNCTIONS = [Fn(f"inflection:{name}", params=["str"], gen=one) for name in TEXT] + [
    Fn("inflection:camelize", params=["str"], kwargs={"uppercase_first_letter": "bool"},
       gen=camel),
    Fn("inflection:parameterize", params=["str", "str"], gen=param, base=(["a b", "-"], {})),
    Fn("inflection:ordinal", params=["int|float|numstr"], gen=number, base=([1], {})),
    Fn("inflection:ordinalize", params=["int|float|numstr"], gen=number, base=([1], {})),
]
