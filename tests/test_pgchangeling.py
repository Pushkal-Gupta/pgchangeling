"""PGchangeling: record calls to the old code, replay them on the new, cluster mismatches."""

from __future__ import annotations

import contextlib
import sys
import textwrap
import types
from pathlib import Path

import pytest

from pgchangeling import (
    Adapter,
    Call,
    Recorder,
    _judge,
    cluster,
    load_tape,
    match_rate,
    replay,
    save_tape,
)


@pytest.fixture
def lib(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    """A small 'old' library on sys.path."""
    (tmp_path / "oldlib.py").write_text(textwrap.dedent('''
        def slugify(text, sep="-"):
            return sep.join(w.lower() for w in text.split())

        def ratio(a, b):
            return a / b

        class Box:
            def size(self):
                return 3
    '''))
    monkeypatch.syspath_prepend(str(tmp_path))
    import importlib
    sys.modules.pop("oldlib", None)
    return importlib.import_module("oldlib")


def test_recorder_captures_results_and_errors(lib: types.ModuleType) -> None:
    with Recorder(["oldlib:slugify", "oldlib:ratio"]) as rec:
        assert lib.slugify("Hello Big World") == "hello-big-world"
        lib.slugify("A b", sep="_")
        with pytest.raises(ZeroDivisionError):
            lib.ratio(1, 0)
        lib.ratio(6, 3)
    calls = rec.calls
    assert [c.fn for c in calls] == ["oldlib:slugify"] * 2 + ["oldlib:ratio"] * 2
    assert calls[0].args == ["Hello Big World"] and calls[0].result == "hello-big-world"
    assert calls[1].kwargs == {"sep": "_"}
    assert calls[2].error == "ZeroDivisionError" and calls[2].result is None
    assert calls[3].result == 2.0
    # patching is undone
    assert lib.slugify.__name__ == "slugify" and not hasattr(lib.slugify, "__wrapped__")


def test_unserialisable_calls_are_skipped_and_counted(lib: types.ModuleType) -> None:
    with Recorder(["oldlib:slugify"]) as rec, contextlib.suppress(AttributeError):
        lib.slugify(object())
    assert rec.calls == [] and rec.skipped == 1


def test_nested_calls_record_only_the_outer_one(lib: types.ModuleType,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    orig = lib.slugify

    def outer(text: str) -> str:
        return lib.slugify(text) + "!"

    monkeypatch.setattr(lib, "shout", outer, raising=False)
    with Recorder(["oldlib:slugify", "oldlib:shout"]) as rec:
        lib.shout("Hi There")
    assert [c.fn for c in rec.calls] == ["oldlib:shout"]
    assert lib.slugify is orig


def test_tape_round_trip(tmp_path: Path) -> None:
    calls = [Call(fn="m:f", args=[1, "a"], kwargs={"k": [1, 2]}, result={"x": 1}),
             Call(fn="m:g", args=[], kwargs={}, error="ValueError")]
    save_tape(tmp_path / "t.jsonl", calls)
    assert load_tape(tmp_path / "t.jsonl") == calls


NEW_IMPL = textwrap.dedent('''
    import json, sys
    def slugify(text, sep="-"):
        return sep.join(w.lower() for w in text.split(" "))   # bug: split(" ")
    def ratio(a, b):
        if b == 0:
            raise ValueError("zero")                            # bug: wrong error type
        return a / b
    FNS = {"oldlib:slugify": slugify, "oldlib:ratio": ratio}
    for line in sys.stdin:
        req = json.loads(line)
        try:
            out = {"result": FNS[req["fn"]](*req["args"], **req["kwargs"])}
        except KeyError:
            out = {"unsupported": True}
        except Exception as e:
            out = {"error": type(e).__name__}
        sys.stdout.write(json.dumps(out) + "\\n"); sys.stdout.flush()
''')


def test_replay_finds_and_clusters_the_mismatches(tmp_path: Path) -> None:
    impl = tmp_path / "newimpl.py"
    impl.write_text(NEW_IMPL)
    tape = [
        Call(fn="oldlib:slugify", args=["a b"], kwargs={}, result="a-b"),
        Call(fn="oldlib:slugify", args=["a  b"], kwargs={}, result="a-b"),
        Call(fn="oldlib:slugify", args=["x   y"], kwargs={}, result="x-y"),
        Call(fn="oldlib:ratio", args=[6, 3], kwargs={}, result=2.0),
        Call(fn="oldlib:ratio", args=[1, 0], kwargs={}, error="ZeroDivisionError"),
        Call(fn="oldlib:missing", args=[], kwargs={}, result=1),
    ]
    results = replay(tape, Adapter([sys.executable, str(impl)]))
    assert [r.ok for r in results] == [True, False, False, True, False, False]
    assert match_rate(results) == pytest.approx(2 / 6)
    groups = cluster(results)
    keys = [(g.fn, g.kind) for g in groups]
    assert keys[0] == ("oldlib:slugify", "value")      # biggest cluster first
    assert len(groups[0].results) == 2
    assert ("oldlib:ratio", "error") in keys and ("oldlib:missing", "unsupported") in keys
    err = next(g for g in groups if g.kind == "error")
    assert "ZeroDivisionError" in err.summary and "ValueError" in err.summary


def test_floats_compare_with_tolerance(tmp_path: Path) -> None:
    impl = tmp_path / "f.py"
    impl.write_text(textwrap.dedent('''
        import json, sys
        for line in sys.stdin:
            sys.stdout.write(json.dumps({"result": 0.1 + 0.2}) + "\\n"); sys.stdout.flush()
    '''))
    tape = [Call(fn="m:f", args=[], kwargs={}, result=0.3)]
    assert replay(tape, Adapter([sys.executable, str(impl)]))[0].ok


def test_a_crashing_adapter_marks_the_rest_failed(tmp_path: Path) -> None:
    impl = tmp_path / "crash.py"
    impl.write_text("import sys; sys.stdin.readline(); sys.exit(3)\n")
    tape = [Call(fn="m:f", args=[], kwargs={}, result=1)] * 3
    results = replay(tape, Adapter([sys.executable, str(impl)], timeout_s=5))
    assert not any(r.ok for r in results)
    assert all(r.kind == "crash" for r in results)


def test_cli_replay_reports_rate_and_groups(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from pgchangeling.cli import app

    impl = tmp_path / "newimpl.py"
    impl.write_text(NEW_IMPL)
    tape = tmp_path / "t.jsonl"
    save_tape(tape, [Call(fn="oldlib:slugify", args=["a b"], result="a-b"),
                     Call(fn="oldlib:slugify", args=["a  b"], result="a-b")])
    out = tmp_path / "report.json"
    res = CliRunner().invoke(app, ["replay", str(tape), "--out", str(out), "--",
                                   sys.executable, str(impl)])
    assert res.exit_code == 1
    assert "1 of 2 calls match (50.00%)" in res.output
    assert "oldlib:slugify: value" in res.output
    import json as _json
    assert _json.loads(out.read_text())["match_rate"] == 0.5


def test_record_main_runs_pytest_under_the_recorder(tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    from pgchangeling.__main__ import main

    (tmp_path / "mylib.py").write_text("def double(x):\n    return 2 * x\n")
    (tmp_path / "test_mylib.py").write_text(
        "import mylib\n\ndef test_double():\n    assert mylib.double(4) == 8\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.chdir(tmp_path)
    sys.modules.pop("mylib", None)
    tape = tmp_path / "tape.jsonl"
    assert main(["--tape", str(tape), "--target", "mylib:double", "--", "-q", "-p",
                 "no:cacheprovider", str(tmp_path / "test_mylib.py")]) == 0
    calls = load_tape(tape)
    assert [(c.fn, c.args, c.result) for c in calls] == [("mylib:double", [4], 8)]


def test_recorder_keeps_named_globals_with_each_call(lib: types.ModuleType) -> None:
    lib.WORDS = {"b", "a"}
    with Recorder(["oldlib:slugify"], state=["oldlib:WORDS"]) as rec:
        lib.slugify("x y")
        lib.WORDS.add("ors")
        lib.slugify("p q")
    assert rec.calls[0].state == {"oldlib:WORDS": ["a", "b"]}
    assert rec.calls[1].state == {"oldlib:WORDS": ["a", "b", "ors"]}


def test_replay_sends_the_recorded_state(tmp_path: Path) -> None:
    impl = tmp_path / "stateful.py"
    impl.write_text(textwrap.dedent('''
        import json, sys
        for line in sys.stdin:
            req = json.loads(line)
            words = set((req.get("state") or {}).get("m:WORDS", []))
            out = {"result": req["args"][0] in words}
            sys.stdout.write(json.dumps(out) + "\\n"); sys.stdout.flush()
    '''))
    tape = [Call(fn="m:has", args=["ors"], result=True, state={"m:WORDS": ["ors"]}),
            Call(fn="m:has", args=["ors"], result=False, state={"m:WORDS": []})]
    assert all(r.ok for r in replay(tape, Adapter([sys.executable, str(impl)])))


def test_a_tape_without_state_replays_as_before(tmp_path: Path) -> None:
    save_tape(tmp_path / "t.jsonl", [Call(fn="m:f", args=[1], result=1)])
    assert load_tape(tmp_path / "t.jsonl")[0].state is None


def test_state_is_taken_before_the_call_changes_it(lib: types.ModuleType,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    lib.SEEN = []

    def remember(x: str) -> int:
        lib.SEEN.append(x)
        return len(lib.SEEN)

    monkeypatch.setattr(lib, "remember", remember, raising=False)
    with Recorder(["oldlib:remember"], state=["oldlib:SEEN"]) as rec:
        lib.remember("a")
        lib.remember("b")
    assert [c.state for c in rec.calls] == [{"oldlib:SEEN": []}, {"oldlib:SEEN": ["a"]}]


def test_a_lone_surrogate_is_skipped_not_fatal(lib: types.ModuleType, tmp_path: Path) -> None:
    with Recorder(["oldlib:slugify"]) as rec:
        lib.slugify("a \ud800 b")
        lib.slugify("ok then")
    assert rec.skipped == 1 and len(rec.calls) == 1
    save_tape(tmp_path / "t.jsonl", rec.calls)  # must not raise
    assert load_tape(tmp_path / "t.jsonl")[0].args == ["ok then"]


def test_recording_a_classmethod_keeps_subclasses_working(tmp_path: Path,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "clslib.py").write_text(textwrap.dedent('''
        class V:
            @classmethod
            def name(cls, x):
                return f"{cls.__name__}:{x}"
            @staticmethod
            def twice(x):
                return 2 * x
        class W(V):
            pass
    '''))
    monkeypatch.syspath_prepend(str(tmp_path))
    import importlib
    sys.modules.pop("clslib", None)
    m = importlib.import_module("clslib")
    with Recorder(["clslib:V.name", "clslib:V.twice"]) as rec:
        assert m.V.name("a") == "V:a"
        assert m.W.name("b") == "W:b"
        assert m.V.twice(3) == 6
    assert [(c.fn, c.args, c.result) for c in rec.calls] == [
        ("clslib:V.name", ["a"], "V:a"), ("clslib:V.name", ["b"], "W:b"),
        ("clslib:V.twice", [3], 6)]
    assert isinstance(m.V.__dict__["name"], classmethod)
    assert m.W.name("c") == "W:c"


def test_a_tape_with_unicode_line_separators_in_its_values_loads(tmp_path: Path) -> None:
    odd = "a\u0085b\u2028c\u2029d\x0be\x0cf\x1cg"
    calls = [Call(fn="m:f", args=[odd], kwargs={}, result=odd)]
    save_tape(tmp_path / "t.jsonl", calls)
    assert load_tape(tmp_path / "t.jsonl") == calls


def test_the_headline_never_rounds_a_mismatch_away() -> None:
    from pgchangeling.cli import _line

    line = _line(3998 / 4000, 4000)
    assert "100.0%" not in line and "3,998 of 4,000" in line
    assert _line(1.0, 4000).startswith("4,000 of 4,000 calls match")


def test_cli_record_runs_the_recorder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from pgchangeling.cli import app

    (tmp_path / "reclib.py").write_text("def inc(x):\n    return x + 1\n")
    (tmp_path / "test_reclib.py").write_text(
        "import reclib\n\ndef test_inc():\n    assert reclib.inc(1) == 2\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.chdir(tmp_path)
    sys.modules.pop("reclib", None)
    tape = tmp_path / "tape.jsonl"
    res = CliRunner().invoke(app, ["record", "--tape", str(tape), "--target", "reclib:inc",
                                   "--", "-q", "-p", "no:cacheprovider",
                                   str(tmp_path / "test_reclib.py")])
    assert res.exit_code == 0, res.output
    assert [(c.fn, c.args, c.result) for c in load_tape(tape)] == [("reclib:inc", [1], 2)]


def test_cli_record_can_import_from_the_current_directory(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from pgchangeling.cli import app

    (tmp_path / "cwdlib.py").write_text("def neg(x):\n    return -x\n")
    (tmp_path / "test_cwdlib.py").write_text(
        "import cwdlib\n\ndef test_neg():\n    assert cwdlib.neg(1) == -1\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [p for p in sys.path if p not in ("", str(tmp_path))])
    sys.modules.pop("cwdlib", None)
    res = CliRunner().invoke(app, ["record", "--tape", "t.jsonl", "--target", "cwdlib:neg",
                                   "--", "-q", "-p", "no:cacheprovider", "test_cwdlib.py"])
    assert res.exit_code == 0, res.output
    assert [c.result for c in load_tape(tmp_path / "t.jsonl")] == [-1]


def test_cli_record_passes_coverage_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from pgchangeling.cli import app

    (tmp_path / "covcli.py").write_text("def inc(x):\n    return x + 1\n")
    (tmp_path / "test_covcli.py").write_text(
        "import covcli\n\ndef test_inc():\n    assert covcli.inc(1) == 2\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.chdir(tmp_path)
    sys.modules.pop("covcli", None)
    res = CliRunner().invoke(app, ["record", "--tape", "t.jsonl", "--target", "covcli:inc",
                                   "--coverage", "--", "-q", "-p", "no:cacheprovider",
                                   "test_covcli.py"])
    assert res.exit_code == 0, res.output
    import json as _json

    cov = _json.loads((tmp_path / "t.coverage.json").read_text())
    assert cov["scope"] == ["covcli"] and cov["lines"] == [2, 2]


def test_whole_numbers_compare_exactly_and_huge_ints_never_crash(tmp_path: Path) -> None:
    impl = tmp_path / "echo.py"
    impl.write_text(textwrap.dedent('''
        import json, sys
        for line in sys.stdin:
            req = json.loads(line)
            sys.stdout.write(json.dumps({"result": req["kwargs"]["answer"]}) + "\\n")
            sys.stdout.flush()
    '''))
    big = 2**53 + 1  # the first whole number a float cannot hold
    huge = 10**400  # past 1e308, so it cannot become a float at all
    cases = [
        (big, big, True),
        (big, big - 1, False),  # within the float tolerance, but a different number
        (huge, huge, True),
        (huge, huge + 1, False),
        (huge, 1e308, False),  # comparing it with a float must not raise OverflowError
        (1e308, huge, False),
        (3, 3.0, True),  # an int and a float still compare within the tolerance
    ]
    tape = [Call(fn="m:f", kwargs={"answer": got}, result=want) for want, got, _ in cases]
    results = replay(tape, Adapter([sys.executable, str(impl)], timeout_s=10))
    assert [r.ok for r in results] == [ok for _, _, ok in cases]
    assert all(r.kind in ("match", "value") for r in results)


def test_cluster_keeps_value_paths_whose_keys_hold_the_word_at_apart() -> None:
    # Found by the release tests (qa/, errorguess on cluster): the path was cut at the last
    # " at " of "differs at $.x at y", so dict keys "x at y" and "q at y" made one group.
    tape = [Call(fn="m:f", result={"x at y": 1}), Call(fn="m:f", result={"q at y": 1})]
    answers = [{"result": {"x at y": 2}}, {"result": {"q at y": 2}}]
    groups = cluster([_judge(c, a) for c, a in zip(tape, answers, strict=True)])
    assert sorted(g.summary for g in groups) == [
        "m:f: value ($.q at y), 1 call(s)", "m:f: value ($.x at y), 1 call(s)"]
