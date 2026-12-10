"""Fresh-input spec for micrograd at a0e1b7a (pgchangeling-micrograd-rs).

micrograd works with graphs of Value objects, so the port's adapter answers the JSON
wrappers in the port's `fuzz/micrograd_calls.py`; set MICROGRAD_WRAPPERS to that directory
and MICROGRAD_SRC to a checkout of the original. Inputs are written from micrograd's
source and notebooks: random graphs of every op, and chains straddling the recursion limit
(backward() recurses). Reference: the Python the port's README names (3.11.4).
"""

from __future__ import annotations

import os
import random
import sys
from typing import Any

from pgchangeling.fresh import Fn

sys.path.insert(0, os.environ["MICROGRAD_WRAPPERS"])

# The port's tapes were recorded by its fuzz/record.py, which calls each wrapper from its
# main(): one frame below a script's top level. Near the recursion limit that frame decides
# the answer, so the fresh stage records at the same depth.
CALLER_FRAMES = 1

BIN = ["add", "sub", "mul", "div"]
CONST = ["add_c", "radd_c", "sub_c", "rsub_c", "mul_c", "rmul_c", "div_c", "rdiv_c"]
UN = ["neg", "tanh", "relu", "exp"]


def num(rng: random.Random) -> Any:
    k = rng.random()
    if k < 0.8:
        return rng.uniform(-3, 3)
    if k < 0.9:
        return rng.randint(-5, 5)
    return rng.choice([0.0, -0.0, 1e-300, 1e300, "inf", "-inf", "nan"])


def graph(rng: random.Random, leaves: int, n: int) -> tuple[list[Any], list[Any]]:
    lv = [num(rng) for _ in range(leaves)]
    ops: list[Any] = []
    size = leaves
    for _ in range(n):
        k = rng.random()
        a, b = rng.randrange(size), rng.randrange(size)
        if k < 0.35:
            ops.append([rng.choice(BIN), a, b])
        elif k < 0.6:
            name = rng.choice(CONST)
            ops.append([name, num(rng), a] if name.startswith("r") else [name, a, num(rng)])
        elif k < 0.9:
            ops.append([rng.choice(UN), a])
        else:
            ops.append(["pow", a, rng.choice([2, 3, 0, -1, 0.5, 2.0])])
        size += 1
    return lv, ops


def deep(rng: random.Random) -> tuple[list[Any], list[Any]]:
    """A chain near the recursion limit; some ops reach back to the leaf, so the graph's
    shape (and the order backward() visits it) matters, not only its length."""
    n = rng.choice([rng.randint(900, 1100), rng.randint(970, 1010)])
    ops = [rng.choice([["add_c", i, 1e-3], ["mul_c", i, 1.0001], ["tanh", i], ["neg", i],
                       ["sub", i, 0], ["add", i, i]]) for i in range(n)]
    return [rng.uniform(-0.1, 0.1)], ops


def expr(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    lv, ops = deep(rng) if rng.random() < 0.12 else graph(rng, rng.randint(1, 5),
                                                         rng.randint(1, 30))
    args: list[Any] = [lv, ops]
    if rng.random() < 0.3:
        args.append(rng.choice([0, 1, 2, 3]))
    return args, {}


def neuron(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    nin = rng.randint(0, 6)
    return [rng.randint(0, 2**32), nin, [num(rng) for _ in range(nin)],
            rng.random() < 0.5], {}


def layer(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    nin = rng.randint(0, 5)
    return [rng.randint(0, 2**32), nin, rng.randint(0, 5),
            [rng.uniform(-2, 2) for _ in range(nin)]], {}


def mlp_forward(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    nin = rng.randint(1, 4)
    nouts = [rng.randint(1, 4) for _ in range(rng.randint(1, 3))]
    return [rng.randint(0, 2**32), nin, nouts, [rng.uniform(-2, 2) for _ in range(nin)]], \
        {"backward": rng.random() < 0.5}


def mlp_train(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    nin = rng.randint(1, 3)
    rows = rng.randint(1, 4)
    xs = [[rng.uniform(-2, 2) for _ in range(nin)] for _ in range(rows)]
    ys = [rng.choice([-1.0, 1.0]) for _ in range(rows)]
    kw: dict[str, Any] = {"loss": rng.choice(["mse", "svm"])}
    return [rng.randint(0, 2**32), nin, [rng.randint(1, 4), 1], xs, ys,
            rng.randint(0, 8)], kw


def draw(rng: random.Random) -> tuple[list[Any], dict[str, Any]]:
    lv, ops = graph(rng, rng.randint(1, 3), rng.randint(1, 6))
    return [lv, ops], {}


FUNCTIONS = [
    Fn("micrograd_calls:expr", params=["list", "list", "int", "int"], gen=expr,
       base=([[1.0, 2.0], [["mul", 0, 1]]], {})),
    Fn("micrograd_calls:neuron", params=["int", "int", "list", "bool"], gen=neuron),
    Fn("micrograd_calls:layer", params=["int", "int", "int", "list"], gen=layer),
    Fn("micrograd_calls:mlp_forward", params=["int", "int", "list", "list"], gen=mlp_forward),
    Fn("micrograd_calls:mlp_train", params=["int", "int", "list", "list", "list", "int"],
       gen=mlp_train, base=([1, 2, [2, 1], [[0.5, -0.5]], [1.0], 2], {})),
    Fn("micrograd_calls:draw", params=["list", "list"], gen=draw,
       base=([[1.0, 2.0], [["add", 0, 1]]], {})),
]
