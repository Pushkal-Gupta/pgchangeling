"""White-box measurement: CFG, basis paths, conditions, MC/DC, loops, def-use, the
instrumenter that measures them while a tape is recorded, and the white-box runner."""

from __future__ import annotations

import contextlib
import json
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from pgchangeling import Recorder, save_tape
from pgchangeling.qa import instrument as ins

# --- helpers ---------------------------------------------------------------------------------


def _module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, src: str) -> None:
    (tmp_path / f"{name}.py").write_text(textwrap.dedent(src), encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop(name, None)


def _measure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, src: str, fn: str,
             calls: list[tuple[object, ...]]) -> ins.FunctionMeasure:
    _module(tmp_path, monkeypatch, name, src)
    import importlib

    mod = importlib.import_module(name)
    target = f"{name}:{fn}"
    with ins.Instrumenter([target]) as inst:
        assert inst.skipped == {}
        f = getattr(mod, fn)
        for args in calls:
            with contextlib.suppress(Exception):
                f(*args)
    return inst.measure()[target]


# --- control flow and basis paths ------------------------------------------------------------

CFG_SAMPLES = {
    "straight": ("def f(x):\n    y = x\n    return y\n", 1),
    "one_if": ("def f(x):\n    if x:\n        return 1\n    return 0\n", 2),
    "if_elif_else": ("def f(x):\n    if x > 0:\n        r = 1\n    elif x < 0:\n        r = -1\n"
                     "    else:\n        r = 0\n    return r\n", 3),
    "loop_with_if": ("def f(xs):\n    t = 0\n    for x in xs:\n        if x > 0:\n"
                     "            t += x\n    return t\n", 3),
    "while_break": ("def f(n):\n    while n > 0:\n        if n == 3:\n            break\n"
                    "        n -= 1\n    return n\n", 3),
    "try_two_handlers": ("def f(x):\n    try:\n        y = int(x)\n    except ValueError:\n"
                         "        y = 0\n    except TypeError:\n        y = -1\n    return y\n",
                         3),
}


@pytest.mark.parametrize("name", sorted(CFG_SAMPLES))
def test_complexity_matches_mccabe_and_basis_size_equals_it(name: str) -> None:
    src, expected = CFG_SAMPLES[name]
    m = ins.source_model(src, "f")
    assert m.complexity == expected
    basis, hit = ins.basis_paths(m, [])
    assert hit == 0
    assert len(basis) == m.complexity


def test_basis_paths_prefer_the_paths_runs_took(tmp_path: Path,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    src = CFG_SAMPLES["if_elif_else"][0]
    fm = _measure(tmp_path, monkeypatch, "bp_mod", src, "f", [(1,), (-1,)])
    assert fm.complexity == 3
    assert fm.basis_hit == 2
    assert [p["taken"] for p in fm.basis] == [True, True, False]
    fm2 = _measure(tmp_path, monkeypatch, "bp_mod2", src, "f", [(1,), (-1,), (0,)])
    assert fm2.basis_hit == 3


def test_dead_code_after_return_is_pruned_and_listed() -> None:
    m = ins.source_model("def f():\n    return 1\n    x = 2\n", "f")
    assert m.complexity == 1
    assert len(m.dead) == 1


# --- conditions, MCC and MC/DC ---------------------------------------------------------------

MCDC_SRC = """
def f(a, b, c):
    if (a and b) or c:
        return 1
    return 0
"""


def test_textbook_mcdc_pairs_for_a_and_b_or_c(tmp_path: Path,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    # The classic minimal unique-cause set for (a and b) or c, n + 1 = 4 vectors:
    # TTF -> T, FTF -> F (a), TFF -> F (b), TFT -> T (c).
    calls = [(True, True, False), (False, True, False), (True, False, False),
             (True, False, True)]
    fm = _measure(tmp_path, monkeypatch, "mcdc_mod", MCDC_SRC, "f", calls)
    conds = {c["condition"]: c for c in fm.conditions}
    assert set(conds) == {"a", "b", "c"}
    # Python short-circuits: a=F skips b; a=b=T skips c.
    assert conds["a"]["kind"] == "unique-cause"
    assert sorted(conds["a"]["pair"]) == ["F-F", "TT-"]
    assert conds["b"]["kind"] == "unique-cause"
    assert sorted(conds["b"]["pair"]) == ["TFF", "TT-"]
    assert conds["c"]["kind"] == "unique-cause"
    assert sorted(conds["c"]["pair"]) == ["TFF", "TFT"]
    assert all(c["true"] and c["false"] for c in conds.values())


def test_masking_mcdc_when_no_unique_cause_pair_exists() -> None:
    tree = ("or", [("and", [("leaf", 0), ("leaf", 1)]), ("leaf", 2)])
    out = ins.mcdc_pairs(tree, 3, [((True, True, None), True), ((False, None, False), False)])
    assert out[0]["kind"] == "unique-cause"
    masked = ins.mcdc_pairs(tree, 3, [((True, True, None), True),
                                      ((False, None, True), True),
                                      ((True, False, False), False)])
    # a: TT- (T) vs ... TFF (F) differs in b too and a is not decisive in TFF: no pair.
    assert masked[0]["kind"] == ""
    # a and c both differ, but a decides in each evaluation (c is false, or masked by a
    # true `a and b`): a masking pair, not a unique-cause one.
    tree2 = ("and", [("leaf", 0), ("or", [("leaf", 1), ("leaf", 2)])])
    m2 = ins.mcdc_pairs(tree2, 3, [((True, True, None), True), ((False, None, None), False),
                                   ((True, False, True), True)])
    assert m2[0]["kind"] == "unique-cause"
    m3 = ins.mcdc_pairs(tree2, 3, [((True, False, True), True), ((False, None, None), False)])
    assert m3[0]["kind"] == "unique-cause"  # skipped conditions are don't-care
    m4 = ins.mcdc_pairs(tree, 3, [((True, True, None), True), ((True, False, False), False),
                                  ((False, None, False), False), ((True, False, True), True)])
    assert m4[0]["kind"] == "unique-cause"


def test_mcc_combinations_respect_short_circuit() -> None:
    tree = ("or", [("and", [("leaf", 0), ("leaf", 1)]), ("leaf", 2)])
    combos = ["".join("-" if x is None else "T" if x else "F" for x in v)
              for v in ins.mcc_combinations(tree, 3)]
    assert sorted(combos) == sorted(["TT-", "TFT", "TFF", "F-T", "F-F"])


def test_condition_without_both_values_is_reported(tmp_path: Path,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    fm = _measure(tmp_path, monkeypatch, "cond_mod", MCDC_SRC, "f", [(True, True, False)])
    a = next(c for c in fm.conditions if c["condition"] == "a")
    assert a["true"] and not a["false"] and a["kind"] == ""
    mcc = fm.mcc[0]
    assert mcc["seen"] == ["TT-"]
    assert len(mcc["missing"]) == 4


# --- loops -----------------------------------------------------------------------------------

LOOP_SRC = """
def total(xs):
    t = 0
    for x in xs:
        t += x
    return t


def countdown(n):
    while n > 0:
        n -= 1
    return n


def forever(xs):
    i = 0
    while True:
        if i >= len(xs):
            break
        i += 1
    return i
"""


def test_loop_counts_zero_one_two_many(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fm = _measure(tmp_path, monkeypatch, "loop_mod", LOOP_SRC, "total",
                  [([],), ([1],), ([1, 2],), ([1, 2, 3, 4, 5],)])
    (lp,) = fm.loops
    assert lp["classes"] == {"0": True, "1": True, "2": True, "many": True}
    assert lp["entries"] == 4 and lp["max"] == 5


def test_while_loop_counts_and_missing_class(tmp_path: Path,
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    fm = _measure(tmp_path, monkeypatch, "loop_mod2", LOOP_SRC, "countdown", [(0,), (2,)])
    (lp,) = fm.loops
    assert lp["classes"] == {"0": True, "1": False, "2": True, "many": False}


def test_while_true_marks_zero_iterations_infeasible(tmp_path: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    fm = _measure(tmp_path, monkeypatch, "loop_mod3", LOOP_SRC, "forever", [([],), ([1, 2],)])
    (lp,) = fm.loops
    assert "0" in lp["infeasible"]
    # the body runs once even for [] (the test of the `if` is evaluated, then break)
    assert lp["classes"]["1"] and lp["classes"]["many"]


# --- def-use ---------------------------------------------------------------------------------

DU_SRC = """
def f(x):
    y = x + 1
    if y > 3:
        y = 0
    return y
"""


def test_def_use_pairs_are_the_textbook_ones(tmp_path: Path,
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    fm = _measure(tmp_path, monkeypatch, "du_mod", DU_SRC, "f", [(5,)])
    pairs = {(p["var"], p["def"], p["use"]): p["hit"] for p in fm.pairs}
    assert pairs == {
        ("x", "entry", "L3"): True,
        ("y", "L3", "L4->L5"): True,      # p-use, true edge
        ("y", "L3", "L4->L6"): False,     # p-use, false edge
        ("y", "L3", "L6"): False,         # c-use when the if is false
        ("y", "L5", "L6"): True,
    }
    defs = {(d["var"], d["def"]): d["hit"] for d in fm.defs}
    assert defs == {("x", "entry"): True, ("y", "L3"): True, ("y", "L5"): True}
    fm2 = _measure(tmp_path, monkeypatch, "du_mod2", DU_SRC, "f", [(5,), (0,)])
    assert all(p["hit"] for p in fm2.pairs)


# --- results do not change -------------------------------------------------------------------

SAMPLE = """
def classify(xs, limit=3):
    out = []
    for x in xs:
        if x is None or (isinstance(x, int) and x < 0):
            out.append("bad")
            continue
        out.append("big" if x > limit else "small")
    while len(out) > 5:
        out.pop()
    return out


def ratio(a, b):
    try:
        return a / b
    except ZeroDivisionError:
        raise


class Box:
    def __init__(self, v):
        self.v = v

    def double(self):
        return self.v * 2 if self.v else 0
"""


def _record(targets: list[str], tape: Path, instrument: bool) -> None:
    import importlib

    mod = importlib.import_module("same_mod")
    ctx = ins.Instrumenter(targets) if instrument else None
    if ctx:
        ctx.__enter__()
    try:
        with Recorder(targets) as rec:
            for xs in ([], [1, None, -2, 7], list(range(9)), ["x"] if False else [4]):
                mod.classify(xs)
            for a, b in ((1, 2), (1, 0)):
                with contextlib.suppress(ZeroDivisionError):
                    mod.ratio(a, b)
            mod.Box(3).double()
            mod.Box(0).double()
        save_tape(tape, rec.calls)
    finally:
        if ctx:
            ctx.__exit__(None, None, None)
            assert ctx.skipped == {}


def test_tapes_are_byte_identical_with_and_without_instrumentation(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _module(tmp_path, monkeypatch, "same_mod", SAMPLE)
    targets = ["same_mod:classify", "same_mod:ratio", "same_mod:Box.double"]
    plain, measured = tmp_path / "plain.jsonl", tmp_path / "measured.jsonl"
    _record(targets, plain, instrument=False)
    _record(targets, measured, instrument=True)
    assert plain.read_bytes() == measured.read_bytes()
    assert len(plain.read_bytes().splitlines()) == 6  # Box.double: self is not JSON
    # and the instrumenter put the original code back
    import same_mod

    assert "_pgc_rt" not in vars(same_mod)
    assert "_pgc_r" not in same_mod.classify.__code__.co_varnames


def test_instrumenter_measures_methods_and_handlers(tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    _module(tmp_path, monkeypatch, "meth_mod", SAMPLE)
    import meth_mod

    with ins.Instrumenter(["meth_mod:Box.double", "meth_mod:ratio"]) as inst:
        meth_mod.Box(3).double()
        meth_mod.Box(0).double()
        meth_mod.ratio(4, 2)
        with pytest.raises(ZeroDivisionError):
            meth_mod.ratio(1, 0)
    got = inst.measure()
    dbl = got["meth_mod:Box.double"]
    assert dbl.calls == 2
    (c,) = dbl.conditions
    assert c["true"] and c["false"]
    r = got["meth_mod:ratio"]
    assert r.calls == 2
    # the re-raise is a `raise` statement, so that call is a modelled path to EXIT
    assert r.unmapped_calls == 0
    assert (r.complexity, r.basis_hit) == (2, 2)


def test_async_function_is_skipped_with_a_reason(tmp_path: Path,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    _module(tmp_path, monkeypatch, "async_mod", "async def f():\n    return 1\n")
    with ins.Instrumenter(["async_mod:f"]) as inst:
        pass
    assert "async" in inst.skipped["async_mod:f"]


# --- the white-box runner ------------------------------------------------------------------

ORIG = '''
def sign(x):
    """The sign of x."""
    if x > 0:
        return 1
    if x < 0:
        return -1
    return 0


def total(xs):
    t = 0
    for x in xs:
        t += x
    return t
'''

PY_PORT = '''
"""Port served over the adapter protocol."""

import json
import sys
from collections.abc import Callable
from typing import Any


def sign(x: int) -> int:
    if x > 0:
        return 1
    if x < 0:
        return -1
    return 0


def total(xs: list[int]) -> int:
    t = 0
    for x in xs:
        t += x
    return t


def main() -> None:
    fns: dict[str, Callable[..., Any]] = {
        "orig_pkg:sign": sign,
        "orig_pkg:total": total,
    }
    for line in sys.stdin:
        req = json.loads(line)
        print(json.dumps({"result": fns[req["fn"]](*req["args"])}), flush=True)


if __name__ == "__main__":
    main()
'''


def _package(tmp_path: Path, calls: list[tuple[str, list[object], object]]) -> Path:
    root = tmp_path / "pkg"
    (root / "orig").mkdir(parents=True)
    (root / "orig" / "orig_pkg.py").write_text(ORIG, encoding="utf-8")
    (root / "port").mkdir()
    (root / "port" / "port.py").write_text(PY_PORT, encoding="utf-8")
    tapes = root / "shadow" / "qa"
    tapes.mkdir(parents=True)
    from pgchangeling import Call

    save_tape(tapes / "ep.jsonl", [Call(fn=f, args=a, result=r) for f, a, r in calls])
    return root


SPEC = {
    "targets": ["orig_pkg:sign", "orig_pkg:total"],
    "original_path": ["orig"],
    "language": "python",
    "port_dir": "port",
    "port_sources": ["port.py"],
}


def test_white_run_reports_every_white_technique(tmp_path: Path,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    from pgchangeling.qa import white
    from pgchangeling.qa.model import QAContext

    sys.modules.pop("orig_pkg", None)
    calls: list[tuple[str, list[object], object]] = [
        ("orig_pkg:sign", [3], 1), ("orig_pkg:sign", [-3], -1), ("orig_pkg:sign", [0], 0),
        ("orig_pkg:total", [[]], 0), ("orig_pkg:total", [[1]], 1),
        ("orig_pkg:total", [[1, 2]], 3), ("orig_pkg:total", [[1, 2, 3]], 6),
    ]
    root = _package(tmp_path, calls)
    ctx = QAContext(root=root, port_cmd=[sys.executable, "port/port.py"])
    results = {r.id: r for r in white.run(SPEC, ctx)}
    assert set(results) == {"statement", "branch", "path", "condition", "mcc", "mcdc",
                            "loop", "dataflow", "static"}
    for tid in ("statement", "branch", "path", "condition", "mcc", "mcdc", "loop",
                "dataflow"):
        r = results[tid]
        assert r.family == "white"
        assert r.applies, (tid, r.why_not)
        assert r.ok, (tid, r.notes)
    st = results["statement"]
    assert st.metric.hit == st.metric.total > 0
    assert "port" in st.notes  # port side reported
    assert results["path"].metric.total == 3 + 2
    assert results["mcdc"].notes.count("unique-cause") >= 1
    detail = json.loads((ctx.qa_dir / "white" / "statement.json").read_text())
    assert detail["original"]["unreached"] == []
    assert results["static"].ok, results["static"].notes


def test_white_reports_record_no_absolute_path(tmp_path: Path,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    from pgchangeling.qa import white
    from pgchangeling.qa.model import QAContext

    sys.modules.pop("orig_pkg", None)
    root = _package(tmp_path, [("orig_pkg:sign", [3], 1), ("orig_pkg:total", [[1]], 1)])
    # an absolute port path, as qa/white_harness.py passes it
    ctx = QAContext(root=root, port_cmd=[sys.executable, str(root / "port" / "port.py")])
    white.run(SPEC, ctx)
    written = {p.name: p.read_text() for p in (ctx.qa_dir / "white").glob("*.json")}
    assert "static.json" in written and "statement.json" in written
    for name, text in written.items():
        assert str(root.resolve()) not in text and str(root) not in text, name
        assert str(Path.home()) not in text, name
    static = json.loads(written["static.json"])
    assert all(c.split()[0] in ("ruff", "mypy") for c in static["commands"])
    assert "port/port.py" in json.loads(written["statement.json"])["port"]["command"]


def test_portable_rewrites_root_and_home(tmp_path: Path) -> None:
    from pgchangeling.qa import white

    home = str(Path.home())
    doc = {"a": f"run {tmp_path}/x.py", "b": [f"{home}/bin/tool", str(tmp_path)], "n": 3}
    assert white.portable(doc, tmp_path) == {"a": "run x.py", "b": ["~/bin/tool", "."],
                                             "n": 3}


def test_white_run_fails_on_unreached_without_a_reason(tmp_path: Path) -> None:
    from pgchangeling.qa import white
    from pgchangeling.qa.model import QAContext

    sys.modules.pop("orig_pkg", None)
    root = _package(tmp_path, [("orig_pkg:sign", [3], 1), ("orig_pkg:total", [[1, 2, 3]], 6)])
    ctx = QAContext(root=root)
    results = {r.id: r for r in white.run(SPEC, ctx)}
    assert not results["statement"].ok
    assert not results["branch"].ok
    assert not results["condition"].ok
    assert not results["loop"].ok
    detail = json.loads((ctx.qa_dir / "white" / "statement.json").read_text())
    unreached = detail["original"]["unreached"]
    assert unreached and all(u["reason"] == "" for u in unreached)
    # a reason for each makes the bar
    reasons = {u["id"]: "This line needs a negative input, which the tapes do not hold."
               for u in unreached}
    sys.modules.pop("orig_pkg", None)
    again = {r.id: r for r in white.run({**SPEC, "reasons": reasons}, ctx)}
    assert again["statement"].ok, again["statement"].notes


def test_white_run_flags_a_replay_mismatch_on_the_original(tmp_path: Path) -> None:
    from pgchangeling.qa import white
    from pgchangeling.qa.model import QAContext

    sys.modules.pop("orig_pkg", None)
    root = _package(tmp_path, [("orig_pkg:sign", [3], 99)])
    results = {r.id: r for r in white.run(SPEC, QAContext(root=root))}
    assert "1 call(s) did not reproduce" in results["statement"].notes


# --- static analysis -------------------------------------------------------------------------

def test_static_python_lists_each_finding(tmp_path: Path) -> None:
    from pgchangeling.qa import static

    (tmp_path / "bad.py").write_text("import os\n\ndef f(x):\n    return x\n")
    res = static.run_python(tmp_path, ["bad.py"])
    assert res.tools["ruff"] and res.tools["mypy"]
    rules = {f.rule for f in res.findings}
    assert "F401" in rules  # unused import
    assert any(f.tool == "mypy" for f in res.findings)  # missing annotations under --strict
    suppressed = static.apply_suppressions(
        res.findings, [{"rule": "F401", "path": "bad.py",
                        "reason": "The import is kept for its side effect."}])
    assert all(f.suppressed for f in suppressed if f.rule == "F401")


@pytest.mark.skipif(shutil.which("go") is None, reason="go is not installed")
def test_static_and_coverage_go(tmp_path: Path) -> None:
    from pgchangeling.qa import static, white

    (tmp_path / "go.mod").write_text("module example.com/m\n\ngo 1.21\n")
    (tmp_path / "m.go").write_text(
        "package m\n\nfunc Sign(x int) int {\n\tif x > 0 {\n\t\treturn 1\n\t}\n"
        "\tif x < 0 {\n\t\treturn -1\n\t}\n\treturn 0\n}\n")
    (tmp_path / "m_test.go").write_text(
        'package m\n\nimport "testing"\n\nfunc TestSign(t *testing.T) {\n'
        '\tif Sign(2) != 1 {\n\t\tt.Fatal("x")\n\t}\n}\n')
    res = static.run_go(tmp_path)
    assert "go vet" in res.tools
    assert not [f for f in res.findings if f.tool == "go vet"]
    cov = white.port_coverage("go", tmp_path)
    assert cov.available, cov.why_not
    assert cov.lines_total > cov.lines_hit > 0
    assert cov.unreached  # the negative and zero branches never ran


def test_lcov_parser_counts_lines_and_branches(tmp_path: Path) -> None:
    from pgchangeling.qa import white

    lcov = tmp_path / "lcov.info"
    lcov.write_text("SF:src/lib.rs\nDA:1,1\nDA:2,0\nDA:3,4\nBRDA:2,0,0,1\nBRDA:2,0,1,0\n"
                    "BRDA:3,0,0,-\nend_of_record\n")
    cov = white.parse_lcov(lcov, tmp_path)
    assert (cov.lines_hit, cov.lines_total) == (2, 3)
    assert (cov.branches_hit, cov.branches_total) == (1, 3)
    assert [u["line"] for u in cov.unreached] == [2]


def test_go_profile_parser(tmp_path: Path) -> None:
    from pgchangeling.qa import white

    prof = tmp_path / "cover.out"
    prof.write_text("mode: set\nexample.com/m/m.go:3.24,4.11 1 1\n"
                    "example.com/m/m.go:4.11,6.3 1 0\nexample.com/m/m.go:7.2,7.10 2 1\n")
    cov = white.parse_go_profile(prof)
    assert cov.unit == "statements"
    assert (cov.lines_hit, cov.lines_total) == (3, 4)
    assert cov.unreached == [{"file": "example.com/m/m.go", "line": 4, "end_line": 6}]


def test_subprocess_helpers_record_versions() -> None:
    from pgchangeling.qa import static

    v = static.tool_version([sys.executable, "--version"])
    assert v.startswith("Python")
    assert static.tool_version(["definitely-not-a-tool-xyz"]) == ""
    _ = subprocess  # imported for symmetry with the runner


def test_white_run_reads_the_spec_model(tmp_path: Path) -> None:
    from pgchangeling.qa import white
    from pgchangeling.qa.model import QAContext
    from pgchangeling.qa.spec import Spec

    sys.modules.pop("orig_pkg", None)
    root = _package(tmp_path, [("orig_pkg:sign", [3], 1), ("orig_pkg:sign", [-3], -1),
                               ("orig_pkg:sign", [0], 0)])
    spec = Spec.model_validate({
        "package": {"name": "p", "language": "python", "original_path": "orig",
                    "port_cmd": ["python", "port/port.py"], "port_src": ["port/port.py"]},
        "function": [{"target": "orig_pkg:sign"}],
        "not_applicable": {"loop": "The ported function has no loop at all."},
        "white": {"reasons": {}},
    })
    cfg = white.config(spec)
    assert cfg["targets"] == ["orig_pkg:sign"] and cfg["original_path"] == ["orig"]
    results = {r.id: r for r in white.run(spec, QAContext(root=root))}
    assert results["statement"].ok and results["statement"].side == "both"
    assert results["path"].metric.total == 3
    assert not results["loop"].applies
    assert results["loop"].why_not.startswith("The ported function")


def test_static_dedupes_repeated_findings() -> None:
    from pgchangeling.qa import static

    f = static.Finding("clippy", "clippy::x", "src/lib.rs", 1, "m")
    g = static.Finding("clippy", "clippy::x", "src/lib.rs", 1, "m")
    assert static.dedupe([f, g]) == [f]


def test_js_sources_skip_dependencies(tmp_path: Path) -> None:
    from pgchangeling.qa import static

    (tmp_path / "node_modules" / "x").mkdir(parents=True)
    (tmp_path / "node_modules" / "x" / "i.js").write_text("")
    (tmp_path / "a.mjs").write_text("")
    (tmp_path / "b.ts").write_text("")
    (tmp_path / "b.d.ts").write_text("")
    assert static.js_sources(tmp_path) == ["a.mjs", "b.ts"]


@pytest.mark.skipif(shutil.which("npx") is None or shutil.which("node") is None,
                    reason="node and npx are not installed")
def test_static_javascript_without_local_tools(tmp_path: Path) -> None:
    from pgchangeling.qa import static

    (tmp_path / "sign.mjs").write_text(
        "/** @param {number} x @returns {number} */\nexport function sign(x) {\n"
        "  var unused = 1;\n  if (x == 0) {\n    return 0;\n  }\n  return x > 0 ? 1 : -1;\n}\n")
    res = static.run_typescript(tmp_path)
    assert res.tools["tsc"].startswith("Version"), res.findings
    assert res.tools["eslint"], res.findings
    rules = {f.rule for f in res.findings}
    assert {"eqeqeq", "no-var", "no-unused-vars"} <= rules
    assert not [f for f in res.findings if f.tool == "tsc"]


def test_nothing_to_measure_is_said(tmp_path: Path) -> None:
    from pgchangeling.qa import white
    from pgchangeling.qa.model import QAContext

    sys.modules.pop("orig_pkg", None)
    root = _package(tmp_path, [("orig_pkg:total", [[1, 2, 3]], 6)])
    spec = {**SPEC, "targets": ["orig_pkg:total"]}
    results = {r.id: r for r in white.run(spec, QAContext(root=root))}
    assert results["mcdc"].metric.total == 0
    assert "have none" in results["mcdc"].notes


def test_instrumenter_measures_a_function_reexported_by_a_package(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # python-semver: `semver.compare` is defined in semver/_deprecated.py and re-exported by
    # semver/__init__.py. The instrumented code runs with the defining module's globals, so
    # the runtime must be put there, not in the package named by the target.
    pkg = tmp_path / "reexp"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("from ._impl import sign\n", encoding="utf-8")
    (pkg / "_impl.py").write_text(
        "def sign(x):\n    if x > 0:\n        return 1\n    return 0\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in ("reexp", "reexp._impl"):
        sys.modules.pop(name, None)
    import reexp

    with ins.Instrumenter(["reexp:sign"]) as inst:
        assert inst.skipped == {}
        assert (reexp.sign(3), reexp.sign(-3)) == (1, 0)
    m = inst.measure()["reexp:sign"]
    assert m.calls == 2
    (c,) = m.conditions
    assert c["true"] and c["false"]
    assert reexp.sign(5) == 1  # restored
    assert not any(k.startswith("_pgc") for k in vars(sys.modules["reexp._impl"]))


def test_white_run_replays_the_suite_tapes_in_shadow_too(tmp_path: Path) -> None:
    # The tapes in shadow/ (the port's own suite, random and holdout tapes) are replayed by
    # regression, mutation and artifact; the white-box measures count them as well.
    from pgchangeling import Call
    from pgchangeling.qa import white
    from pgchangeling.qa.model import QAContext

    sys.modules.pop("orig_pkg", None)
    root = _package(tmp_path, [("orig_pkg:sign", [3], 1)])
    save_tape(root / "shadow" / "suite.jsonl",
              [Call(fn="orig_pkg:sign", args=[-3], result=-1),
               Call(fn="orig_pkg:sign", args=[0], result=0)])
    ctx = QAContext(root=root)
    results = {r.id: r for r in white.run(SPEC, ctx)}
    detail = json.loads((ctx.qa_dir / "white" / "statement.json").read_text())
    sign_lines = [u for u in detail["original"]["unreached"] if u["target"] == "orig_pkg:sign"]
    assert sign_lines == [], sign_lines
    assert results["path"].metric.hit >= 3
