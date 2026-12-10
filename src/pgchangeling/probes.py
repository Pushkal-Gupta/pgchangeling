"""A shared library of inputs where Python's own behaviour leaks into a library.

Every real disagreement the 2026-12-10 audit found sat where Python's semantics, not the
library's logic, decide the answer: the 4,300-digit limit of `int()`, the Unicode database
version, dict insertion order, the recursion limit and set order. A builder's tapes probe
the library's grammar; these probes run on every port, whoever built it.

Values are grouped by domain, the kind of value a parameter takes:

- `int`, `float`, `bool`, `none`: the JSON scalars.
- `str`: any text, with multi-byte and astral characters, regular expression syntax and
  character classes (a library that builds a pattern from its input reads them). Text
  parameters also get the code point sweep (`fresh.py`).
- `numstr`: text a library reads as a number (`int(s)`, `float(s)`).
- `list`, `dict`: containers.
- `any`: all of the above.

A parameter's domain may name several, joined with `|` (`"int|numstr"`). Values computed
from Unicode properties (the decimal digits, the whitespace) are read from this Python's
`unicodedata`, so they follow the reference Python the stage runs under.

Only stdlib here: the stage runs in the reference Python, next to the original.
"""

from __future__ import annotations

import functools
import random
import sys
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

DOMAINS = ("int", "float", "bool", "none", "str", "numstr", "list", "dict", "any")

# CPython's default limit on the digits int() reads and str() writes (3.11 and later).
INT_DIGITS: int = getattr(sys.int_info, "default_max_str_digits", 4300) or 4300


@dataclass(frozen=True)
class Probe:
    name: str   # the class of edge case, reported with each disagreement
    value: Any


def domains(spec: str) -> list[str]:
    """`"int|numstr"` -> ["int", "numstr"]; `any` stands for every domain."""
    out: list[str] = []
    for part in spec.split("|"):
        part = part.strip()
        if part == "any":
            out.extend(d for d in DOMAINS if d != "any")
        elif part in DOMAINS:
            out.append(part)
        else:
            raise ValueError(f"unknown domain {part!r}; expected one of {', '.join(DOMAINS)}")
    return list(dict.fromkeys(out))


@functools.cache
def _decimal_zeros() -> list[str]:
    """The zero of every block of decimal digits in this Python's Unicode database."""
    return [chr(cp) for cp in range(sys.maxunicode + 1)
            if not 0xD800 <= cp < 0xE000 and unicodedata.decimal(chr(cp), -1) == 0]


def _spaces() -> list[str]:
    """Every character this Python's str.isspace() accepts, and some it does not that other
    languages count as space (ZWSP, BOM, Mongolian vowel separator)."""
    yes = [chr(cp) for cp in range(0x3001) if chr(cp).isspace()]
    return yes + ["\u200b", "\ufeff", "\u180e", "\u2060"]


def _nest(depth: int, as_dict: bool = False) -> Any:
    value: Any = {} if as_dict else []
    for _ in range(depth):
        value = {"k": value} if as_dict else [value]
    return value


def _int_probes() -> list[Probe]:
    big = [2 ** 31, 2 ** 31 - 1, 2 ** 53, 2 ** 53 + 1, 2 ** 63 - 1, 2 ** 63, 2 ** 64,
           2 ** 64 + 1, 10 ** 18, 10 ** 19, 10 ** 300, 10 ** 309, 10 ** 1000]
    out = [Probe("int-big", v) for v in big + [-v for v in big]]
    out += [Probe("int-digit-limit", 10 ** (INT_DIGITS - 1)),          # INT_DIGITS digits
            Probe("int-digit-limit", -(10 ** INT_DIGITS - 1))]          # the most it writes
    out += [Probe("empty-negative", v) for v in (0, -1, 1, -2, 2, 9, 10, 11, 99, 100, 101)]
    out += [Probe("bool-as-int", v) for v in (True, False)]
    return out


def _float_probes() -> list[Probe]:
    vals = [-0.0, 0.0, 5e-324, -5e-324, 2.2250738585072014e-308, 1.7976931348623157e308,
            -1.7976931348623157e308, 0.1, 0.2 + 0.1, 1e-5, 1e-4, 1e15, 1e16, 1e21, 1e22,
            9007199254740993.0, 123456789.12345679, 0.5, 1.5, 2.5, -2.5, 1.0, -1.0, 100.0,
            1e300, 3.0e-310]
    return [Probe("float-edge", v) for v in vals]


def _digit_limit_strings() -> list[Probe]:
    n = INT_DIGITS
    vals = ["1" * n, "1" * (n + 1), "-" + "1" * (n + 1), "+" + "9" * (n + 1),
            " " + "1" * (n + 1) + " ", "0" * (n + 1), "\u0661" * (n + 1),
            "1_" * (n // 2) + "1" * (n + 1 - n // 2), "1" * (n + 1) + ".5",
            "1" * (n + 1) + "e0", "9" * (n + 1) + ".0"]
    return [Probe("int-digit-limit", v) for v in vals]


def _numstr_probes() -> list[Probe]:
    vals = ["0", "-0", "+0", "00", "007", "1", "-1", "1.5", "-1.5", ".5", "5.", "1e3", "1E-3",
            "1_000", "1__0", "_1", "1_", "0x10", "0b1", "0o7", " 1 ", "\t1\n", "1 2",
            "nan", "NaN", "-nan", "inf", "-inf", "Infinity", "infinity", "1e309", "-1e309",
            "4.9e-324", "1e-400", "9" * 20, "-" + "9" * 20, "", " ", "+", "-", ".", "e5"]
    out = [Probe("numstr-edge", v) for v in vals]
    out += [Probe("unicode-digits", z + chr(ord(z) + 1)) for z in _decimal_zeros()]
    out += [Probe("unicode-digits", v) for v in
            ("\uff11\uff12", "\u0661\u0662.5", "\u00b2", "\u2155", "\U0001d7ce")]
    out += [Probe("whitespace", f"{s}1{s}") for s in _spaces()]
    return out + _digit_limit_strings()


def _str_probes() -> list[Probe]:
    out = [Probe("whitespace", s) for s in _spaces()]
    out += [Probe("whitespace", f"a{s}b") for s in _spaces()]
    out += [Probe("unicode-digits", z) for z in _decimal_zeros()]
    case = ["i", "I", "\u0130", "\u0131", "\u00df", "\ufb03", "\u01c5", "\u03a3", "\u0391\u03a3",
            "\u017f", "\u212a", "\u1e9e", "\u2126", "e\u0301", "\u0345", "\u0149", "\u1f80",
            "Stra\u00dfe", "I\u0307", "\u0587"]
    out += [Probe("unicode-case", s) for s in case]
    control = ["\x00", "\x1c", "\x1d", "\x1e", "\x1f", "\x7f", "\x85", "\u2028", "\u2029",
               "a\x00b", "\r\n", "\x0b\x0c"]
    out += [Probe("control", s) for s in control]
    other = ["\U0001f600", "\U00010d40", "\U0001d7d8", "\u202e", "\u05e2\u05d1\u05e8",
             "\u0627\u0644", "\uffff", "\U0010ffff", "\U000e0001", "\ue000", "a\u200db",
             "\u1100\u1161", "\u0e01\u0e33"]
    out += [Probe("non-bmp", s) for s in other]
    out += [Probe("empty-negative", s) for s in ("", " ", "-", "a", "A", "0")]
    out += [Probe("long", s) for s in ("a" * 10_000, "ab " * 3_000, "\u00e9" * 5_000)]
    out += regex_probes()
    out += positional("ab")
    return out


# Text a library may turn into a regular expression: metacharacters, escapes and character
# classes, with the class escapes Python reads inside a class and ones it refuses.
REGEX = ("[\\d]", "[\\s]", "[\\w]", "[\\n]", "[\\t]", "[\\q]", "[\\D]", "[\\S]", "[\\W]",
         "[^\\d]", "[\\d\\s]", "[\\da]", "[\\a]", "[\\f]", "[\\v]", "[\\b]", "[\\x41]",
         "[\\u0041]", "[\\z]", "[a]", "[^a]", "[a-z]", "x[\\n]s", "x[\\d]s", ".", "^", "$",
         "*", "+", "?", "(", ")", "[", "]", "{", "}", "|", "\\", "a.b", "a|b", "(a)", "a{2}",
         "\\d", "\\w", "\\s", "\\b", "\\B", "\\A", "\\Z", "(?i)a", "(?:a)")


def regex_probes() -> list[Probe]:
    return [Probe("regex", v) for v in REGEX]


# A character of each UTF-8 length (2, 3 and 4 bytes; a letter and an emoji outside the
# BMP) and one whose lowercase is longer than itself.
WIDE_CHARS = ("\u00e9", "\u20ac", "\U0001d400", "\U0001f600", "\u0130")


def positional(s: str) -> list[Probe]:
    """`s` with a multi-byte or astral character at each position: in place of its first
    character, before it, in the middle, at the end, and alone."""
    out: list[str] = []
    mid = len(s) // 2
    for ch in WIDE_CHARS:
        out += [ch + s[1:], ch + s, s[:mid] + ch + s[mid:], s + ch, ch]
    return [Probe("multi-byte", v) for v in dict.fromkeys(out)]


def _list_probes() -> list[Probe]:
    out = [Probe("recursion", _nest(d)) for d in (100, 500, 900, 950, 990, 995, 1000,
                                                  1005, 1100, 1500)]
    orders: list[list[Any]] = [[3, 1, 2], ["b", "a", "c"], [1, 1, 2, 1], ["10", "9", "1"],
                               [2.5, -0.0, 0.0]]
    out += [Probe("list-order", v) for v in orders]
    empty: list[list[Any]] = [[], [None], [[]], [-1], [""]]
    out += [Probe("empty-negative", v) for v in empty]
    out += [Probe("long", list(range(10_000)))]
    return out


def _dict_probes() -> list[Probe]:
    orders = [{"b": 1, "1": 2}, {"10": 0, "2": 1, "a": 2}, {"z": 1, "a": 2, "m": 3},
              {"-1": 0, "1": 1}, {"01": 0, "1": 1}, {"4294967295": 0, "4294967294": 1},
              {"b": {"y": 1, "0": 2}, "a": 0}, {"1.5": 0, "1": 1}, {" 1": 0, "1": 1}]
    out = [Probe("dict-order", v) for v in orders]
    out += [Probe("recursion", _nest(d, as_dict=True)) for d in (500, 990, 1000, 1100)]
    empty: list[dict[str, Any]] = [{}, {"": None}, {"a": []}]
    out += [Probe("empty-negative", v) for v in empty]
    return out


def probes_for(spec: str) -> list[Probe]:
    """The probes for a parameter of domain `spec`."""
    table: dict[str, Callable[[], list[Probe]]] = {
        "int": _int_probes, "float": _float_probes, "numstr": _numstr_probes,
        "str": _str_probes, "list": _list_probes, "dict": _dict_probes,
        "bool": lambda: [Probe("bool-as-int", True), Probe("bool-as-int", False)],
        "none": lambda: [Probe("none", None)]}
    out: list[Probe] = []
    for d in domains(spec):
        out.extend(table[d]())
    return out


def wrong_types(spec: str) -> list[Probe]:
    """A value of every domain the parameter does not take: error paths."""
    taken = set(domains(spec))
    sample = {"int": 3, "float": 2.5, "bool": True, "none": None, "str": "x",
              "numstr": "12", "list": [1], "dict": {"a": 1}}
    return [Probe("wrong-type", v) for d, v in sample.items()
            if d not in taken and not (d == "numstr" and "str" in taken)]


# --- random values ---------------------------------------------------------------------

_ALPHABETS = ["abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "0123456789",
              " -_.,'/:;!?()[]{}+*&%$#@", "\t\n\r\x0b\x0c\x85\xa0\u2028\u3000",
              "\u00e9\u00df\u0130\u0131\u03a3\u017f\u212a\ufb03"]


def random_text(rng: random.Random, max_len: int = 20) -> str:
    out = []
    for _ in range(rng.randint(0, max_len)):
        k = rng.random()
        if k < 0.85:
            out.append(rng.choice(rng.choice(_ALPHABETS)))
        else:
            cp = rng.randrange(0x20, 0x323B0)
            out.append(chr(cp) if not 0xD800 <= cp < 0xE000 else "a")
    return "".join(out)


def random_numstr(rng: random.Random) -> str:
    sign = rng.choice(["", "", "-", "+"])
    digits = "".join(rng.choice("0123456789") for _ in range(rng.choice([1, 1, 2, 3, 6, 20])))
    if rng.random() < 0.3:
        digits += "." + "".join(rng.choice("0123456789") for _ in range(rng.randint(0, 6)))
    if rng.random() < 0.1:
        digits += rng.choice(["e", "E"]) + str(rng.randint(-30, 30))
    if rng.random() < 0.1:
        digits = digits[:1] + "_" + digits[1:]
    pad = rng.choice(["", "", "", " ", "\t", "\u3000"])
    return pad + sign + digits + pad


def random_int(rng: random.Random) -> int:
    k = rng.random()
    if k < 0.4:
        return rng.randint(-1000, 1000)
    if k < 0.7:
        return rng.randint(-10 ** 9, 10 ** 9)
    if k < 0.85:
        e = rng.randint(1, 40)
        return int(10 ** e) + rng.randint(-2, 2)
    bound = 1 << rng.randint(1, 200)
    value: int = rng.randint(-bound, bound)
    return value


def random_float(rng: random.Random) -> float:
    k = rng.random()
    if k < 0.4:
        return rng.uniform(-1000.0, 1000.0)
    if k < 0.6:
        return float(rng.randint(-10 ** 6, 10 ** 6))
    if k < 0.9:
        return rng.uniform(-1.0, 1.0) * 10.0 ** rng.randint(-30, 30)
    return rng.choice([0.5, 1.5, 2.5, 0.1, 1e-7, 1e21, -0.0, 0.0])


def random_value(spec: str, rng: random.Random, depth: int = 0) -> Any:
    """A random value of domain `spec`."""
    d = rng.choice(domains(spec))
    if d == "int":
        return random_int(rng)
    if d == "float":
        return random_float(rng)
    if d == "bool":
        return rng.random() < 0.5
    if d == "none":
        return None
    if d == "str":
        return random_text(rng)
    if d == "numstr":
        return random_numstr(rng)
    leaf = "int|float|str|bool|none" if depth >= 2 else "any"
    if d == "list":
        return [random_value(leaf, rng, depth + 1) for _ in range(rng.randint(0, 5))]
    return {random_text(rng, 6) if rng.random() < 0.7 else str(rng.randint(0, 99)):
            random_value(leaf, rng, depth + 1) for _ in range(rng.randint(0, 5))}


def default_value(spec: str) -> Any:
    """A plain value of the first domain in `spec`: the background for a probe."""
    return {"int": 1, "float": 1.5, "bool": False, "none": None, "str": "a",
            "numstr": "1", "list": [], "dict": {}}[domains(spec)[0]]
