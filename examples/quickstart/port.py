"""A stand-in "port" of slugs.py, speaking the adapter protocol on stdin and stdout.

A real port would be in another language; the protocol is the same. It has two bugs on
purpose, so the replay has something to find.
"""

import json
import sys


def slugify(text, sep="-"):
    return sep.join(w.lower() for w in text.split(" "))  # bug: split(" ") keeps empty words


def ratio(a, b):
    if b == 0:
        raise ValueError("zero")  # bug: the original raises ZeroDivisionError
    return a / b


FUNCTIONS = {"slugs:slugify": slugify, "slugs:ratio": ratio}

for line in sys.stdin:
    request = json.loads(line)
    fn = FUNCTIONS.get(request["fn"])
    if fn is None:
        answer = {"unsupported": True}
    else:
        try:
            answer = {"result": fn(*request["args"], **request["kwargs"])}
        except Exception as exc:
            answer = {"error": type(exc).__name__}
    sys.stdout.write(json.dumps(answer) + "\n")
    sys.stdout.flush()
