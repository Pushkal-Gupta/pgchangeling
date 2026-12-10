"""The recorder keeps argument types faithfully, and the exact comparison mode."""

from __future__ import annotations

import enum
import sys
import textwrap
import types
from pathlib import Path

import pytest

from pgchangeling import Adapter, Call, Recorder, _judge, replay


@pytest.fixture
def lib(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    (tmp_path / "typelib.py").write_text(textwrap.dedent('''
        def intcomma(value):
            return str(value)

        def keys(d):
            return sorted(type(k).__name__ for k in d)

        def one(value):
            return 1
    '''))
    monkeypatch.syspath_prepend(str(tmp_path))
    import importlib
    sys.modules.pop("typelib", None)
    return importlib.import_module("typelib")


def test_a_tuple_argument_is_skipped_not_recorded_as_a_list(lib: types.ModuleType) -> None:
    # intcomma((1, 2)) gives "(1, 2)"; recorded as [[1, 2]] the call would give "[1, 2]".
    with Recorder(["typelib:intcomma"]) as rec:
        assert lib.intcomma((1, 2)) == "(1, 2)"
        lib.intcomma([1, 2])
    assert rec.skipped == 1
    assert [(c.args, c.result) for c in rec.calls] == [([[1, 2]], "[1, 2]")]


def test_a_non_string_dict_key_in_an_argument_is_skipped(lib: types.ModuleType) -> None:
    with Recorder(["typelib:keys"]) as rec:
        lib.keys({1: "a"})
        lib.keys({"1": "a"})
    assert rec.skipped == 1 and rec.calls[0].result == ["str"]


def test_a_subclass_of_a_json_type_is_skipped(lib: types.ModuleType) -> None:
    class Colour(enum.IntEnum):
        RED = 1

    with Recorder(["typelib:intcomma"]) as rec:
        lib.intcomma(Colour.RED)
        lib.intcomma(True)
    assert rec.skipped == 1 and rec.calls[0].args == [True]


def test_an_argument_too_deep_for_json_is_skipped_not_raised(lib: types.ModuleType) -> None:
    deep: list[object] = []
    for _ in range(100_000):
        deep = [deep]
    with Recorder(["typelib:one"]) as rec:
        assert lib.one(deep) == 1  # the recorder never raises into the caller
    # Python 3.11 and 3.12 cannot write it as JSON: skipped. 3.14 can: kept whole.
    assert (rec.skipped, rec.calls) == (1, []) or rec.calls[0].result == 1


def test_exact_mode_tells_an_int_from_a_float_and_one_ulp_apart() -> None:
    call = Call(fn="m:f", result=1.0)
    assert _judge(call, {"result": 1}).ok                     # tolerant: equal numbers
    assert not _judge(call, {"result": 1}, exact=True).ok     # exact: an int is not a float
    near = Call(fn="m:f", result=0.30000000000000004)
    assert _judge(near, {"result": 0.3}).ok
    bad = _judge(near, {"result": 0.3}, exact=True)
    assert not bad.ok and bad.kind == "value" and "exact" in bad.detail
    assert _judge(near, {"result": 0.30000000000000004}, exact=True).ok


def test_exact_mode_tells_signed_zero_and_dict_key_order() -> None:
    assert not _judge(Call(fn="m:f", result=-0.0), {"result": 0.0}, exact=True).ok
    assert _judge(Call(fn="m:f", result=-0.0), {"result": -0.0}, exact=True).ok
    ordered = Call(fn="m:f", result={"b": 1, "a": 2})
    assert _judge(ordered, {"result": {"a": 2, "b": 1}}).ok
    assert not _judge(ordered, {"result": {"a": 2, "b": 1}}, exact=True).ok
    assert _judge(Call(fn="m:f", result=[1, "x", None, True]),
                  {"result": [1, "x", None, True]}, exact=True).ok
    assert not _judge(Call(fn="m:f", result=[True]), {"result": [1]}, exact=True).ok


PIPE_IMPL = textwrap.dedent('''
    import json, sys
    for line in sys.stdin:
        req = json.loads(line)
        if req["fn"] == "m:die":
            sys.exit(4)
        sys.stdout.write(json.dumps({"result": req["args"][0] * 2}) + "\\n")
        sys.stdout.flush()
''')


def test_a_pipelined_replay_gives_the_same_results_in_order(tmp_path: Path) -> None:
    impl = tmp_path / "pipe.py"
    impl.write_text(PIPE_IMPL)
    tape = [Call(fn="m:f", args=[i], result=2 * i if i % 7 else -1) for i in range(2000)]
    one = replay(tape, Adapter([sys.executable, str(impl)]))
    many = replay(tape, Adapter([sys.executable, str(impl)]), window=64)
    assert [(r.ok, r.kind, r.got) for r in one] == [(r.ok, r.kind, r.got) for r in many]
    assert sum(not r.ok for r in many) == len([i for i in range(2000) if i % 7 == 0])


def test_a_pipelined_replay_marks_the_rest_crashed_when_the_port_exits(tmp_path: Path) -> None:
    impl = tmp_path / "pipe.py"
    impl.write_text(PIPE_IMPL)
    tape = [Call(fn="m:f", args=[1], result=2), Call(fn="m:die", args=[1], result=2),
            Call(fn="m:f", args=[2], result=4)]
    results = replay(tape, Adapter([sys.executable, str(impl)], timeout_s=5), window=8)
    assert [r.kind for r in results] == ["match", "crash", "crash"]
