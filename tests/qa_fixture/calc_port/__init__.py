"""A faithful port of calc.py. QA_BUG (environment) or the serve argument plants one bug."""

import re

BUG = ""
count = 0


def ratio(a, b):
    if BUG == "ratio" and b == 0:
        raise ValueError("zero")
    return a / b


def slugify(text, sep="-"):
    if BUG == "slug" and len(text) > 3 and text.startswith("a"):
        return "WRONG"
    if BUG == "redos" and re.match(r"(a+)+$", text):
        return text
    return sep.join(w.lower() for w in text.split())


def inc():
    global count
    count += 1 if BUG != "state" else 2
    return count


def reset():
    global count
    count = 0
    return count
