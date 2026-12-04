"""Black-box generators: each one is deterministic, records on the original, and the replay
on the port catches a planted bug."""

from __future__ import annotations

import itertools
import shutil
import sys
from pathlib import Path

import pytest

from pgchangeling import load_tape
from pgchangeling.qa import black
from pgchangeling.qa.model import QAContext
from pgchangeling.qa.oracle import Case
from pgchangeling.qa.spec import Param, load_spec

FIXTURE = Path(__file__).parent / "qa_fixture"


@pytest.fixture()
def pkg(tmp_path: Path) -> Path:
    dest = tmp_path / "pkg"
    shutil.copytree(FIXTURE, dest, ignore=shutil.ignore_patterns("shadow", "__pycache__"))
    return dest


def ctx_for(root: Path, bug: str = "", **kw: object) -> QAContext:
    cmd = [sys.executable, "-m", "calc_port.serve"] + ([bug] if bug else [])
    return QAContext(root=root, port_cmd=cmd, **kw)  # type: ignore[arg-type]


# --- generators ----------------------------------------------------------------------------

def test_spec_loads_with_aliases(pkg: Path) -> None:
    spec = load_spec(pkg / "qa" / "spec.toml")
    assert spec.root == pkg
    assert spec.targets == ["calc:ratio", "calc:slugify"]
    ratio = spec.functions[0]
    assert [c.name for c in ratio.params[1].classes] == ["nonzero", "zero"]
    assert ratio.risk.level == "high" and spec.functions[1].risk.level == "high"
    assert spec.machines[0].transitions[0].source == "zero"


def test_ep_has_one_case_per_class_value(pkg: Path) -> None:
    spec = load_spec(pkg / "qa" / "spec.toml")
    cases = black.gen_ep(spec)
    labels = [c.label for c in cases if c.fn == "calc:ratio"]
    assert any("invalid class 'zero'" in s for s in labels)
    assert sum("class 'zero'" in s for s in labels) == 2
    assert black.gen_ep(spec) == cases  # deterministic


def test_bva_goes_either_side_of_each_limit(pkg: Path) -> None:
    spec = load_spec(pkg / "qa" / "spec.toml")
    vals = [c.args[0] for c in black.gen_bva(spec) if c.fn == "calc:ratio"
            and "a at" in c.label]
    assert 1000.0 in vals and -1000.0 in vals
    assert any(v > 1000 for v in vals) and any(v < -1000 for v in vals)
    texts = [c.args[0] for c in black.gen_bva(spec) if c.fn == "calc:slugify"
             and "text at" in c.label]
    assert {39, 40, 41} <= {len(t) for t in texts}


def test_decision_rejects_an_unknown_class(pkg: Path) -> None:
    spec = load_spec(pkg / "qa" / "spec.toml")
    spec.functions[0].rules[0].when = {"b": "nope"}
    with pytest.raises(black.SpecError):
        black.gen_decision(spec)


def test_state_walks_reach_every_transition(pkg: Path) -> None:
    spec = load_spec(pkg / "qa" / "spec.toml")
    cases, notes, metric = black.gen_state(spec)
    assert (metric.hit, metric.total) == (3, 3) and not notes
    last = [c for c in cases if c.seq == 2]
    assert [c.fn for c in last] == ["calc:reset", "calc:inc", "calc:inc", "calc:reset"]


def test_errorguess_adds_builtin_guesses(pkg: Path) -> None:
    cases = black.gen_errorguess(load_spec(pkg / "qa" / "spec.toml"))
    labels = {c.label for c in cases}
    assert "guess: a string divisor" in labels
    assert "guess: one argument short" in labels
    assert any(c.args and c.args[0] is None for c in cases)


@pytest.mark.parametrize("levels", [[2], [2, 2], [3, 3, 3], [2, 3, 4, 2, 5], [3] * 8,
                                    [4, 1, 3], [5, 5, 5, 5]])
def test_ipog_is_a_valid_two_way_cover(levels: list[int]) -> None:
    rows = black.ipog(levels)
    assert black.covers(rows, levels)
    assert all(0 <= r[i] < levels[i] for r in rows for i in range(len(levels)))
    full = 1
    for v in levels:
        full *= v
    assert len(rows) <= full


def test_covers_spots_a_missing_pair() -> None:
    assert not black.covers([[0, 0], [1, 1]], [2, 2])


def test_ipog_is_smaller_than_the_product() -> None:
    rows = black.ipog([3] * 6)
    assert len(rows) < 3**6 and len(rows) <= 20


@pytest.mark.parametrize("name", sorted(black.ARRAYS))
def test_standard_arrays_are_orthogonal(name: str) -> None:
    rows, levels = black.ARRAYS[name]
    expected_runs = {"L4": 4, "L8": 8, "L9": 9, "L16": 16, "L18": 18, "L27": 27}[name]
    assert len(rows) == expected_runs
    assert all(len(r) == len(levels) for r in rows)
    assert black.is_orthogonal(rows, levels)


def test_choose_array_picks_the_smallest_fit() -> None:
    assert black.choose_array([2, 2])[0] == "L4"  # type: ignore[index]
    assert black.choose_array([2, 2, 2, 2])[0] == "L8"  # type: ignore[index]
    assert black.choose_array([3, 3, 2])[0] == "L9"  # type: ignore[index]
    assert black.choose_array([2] + [3] * 5)[0] == "L18"  # type: ignore[index]
    assert black.choose_array([3] * 9)[0] == "L27"  # type: ignore[index]
    assert black.choose_array([2]) is None
    assert black.choose_array([4, 2]) is None
    assert black.choose_array([3] * 14) is None


def test_fuzz_is_seeded() -> None:
    spec = load_spec(FIXTURE / "qa" / "spec.toml")
    assert black.gen_fuzz(spec, 7, 30) == black.gen_fuzz(spec, 7, 30)
    assert black.gen_fuzz(spec, 7, 30) != black.gen_fuzz(spec, 8, 30)
    assert any("malformed" in c.label for c in black.gen_fuzz(spec, 7, 30))


def test_fuzz_value_respects_type() -> None:
    import random
    rng = random.Random(1)
    p = Param(name="n", type="int", min=0, max=10)
    from pgchangeling.qa.spec import classes_of
    declared = [v for c in classes_of(p) for v in c.values]
    vals = [black.fuzz_value(p, rng) for _ in range(200)]
    assert all(isinstance(v, int) or v in declared for v in vals)
    assert "7" in vals  # the invalid class is drawn too


def test_shrink_finds_a_minimal_case() -> None:
    case = Case(fn="m:f", args=["abcdefghij", 937])

    def still(cands: list[Case]) -> int | None:  # fails while the text holds "e"
        return next((i for i, c in enumerate(cands) if "e" in c.args[0]), None)

    small = black.shrink(case, still)
    assert small.args == ["e", 0]


# --- end to end on the fixture -------------------------------------------------------------

@pytest.mark.parametrize("tid", ["ep", "bva", "decision", "state", "usecase", "errorguess",
                                 "pairwise", "oat", "fuzz"])
def test_faithful_port_passes(pkg: Path, tid: str) -> None:
    spec = load_spec(pkg / "qa" / "spec.toml")
    res = black.run(tid, spec, ctx_for(pkg, fuzz_cases=40))
    assert res.ok, res.notes
    assert res.cases > 0 and res.passed == res.cases
    tape = pkg / res.tape
    assert tape.exists() and len(load_tape(tape)) == res.cases


@pytest.mark.parametrize(("tid", "bug"), [("ep", "ratio"), ("bva", "slug"),
                                          ("decision", "ratio"), ("state", "state"),
                                          ("errorguess", "ratio"), ("pairwise", "ratio"),
                                          ("fuzz", "slug")])
def test_planted_bug_is_caught(pkg: Path, tid: str, bug: str) -> None:
    spec = load_spec(pkg / "qa" / "spec.toml")
    res = black.run(tid, spec, ctx_for(pkg, bug, fuzz_cases=80))
    assert not res.ok
    assert res.passed < res.cases
    assert "mismatch" in res.notes


def test_fuzz_mismatch_is_shrunk(pkg: Path) -> None:
    spec = load_spec(pkg / "qa" / "spec.toml")
    res = black.run("fuzz", spec, ctx_for(pkg, "slug", fuzz_cases=80))
    assert "minimal failing case for calc:slugify" in res.notes
    small = load_tape(pkg / "shadow" / "qa" / "fuzz-min.jsonl")
    assert small and len(small[0].args[0]) == 4  # "a" plus three: the smallest that fails


def test_spec_disagreeing_with_the_original_fails(pkg: Path) -> None:
    spec = load_spec(pkg / "qa" / "spec.toml")
    spec.functions[0].rules[0].expect = "result"
    res = black.run("decision", spec, ctx_for(pkg))
    assert not res.ok and "spec disagrees with the original" in res.notes


def test_no_port_is_never_ok(pkg: Path) -> None:
    spec = load_spec(pkg / "qa" / "spec.toml")
    res = black.run("ep", spec, QAContext(root=pkg))
    assert not res.ok and "no port command" in res.notes


def test_missing_usecases_need_a_reason(pkg: Path) -> None:
    spec = load_spec(pkg / "qa" / "spec.toml")
    spec.usecases = []
    res = black.run("usecase", spec, ctx_for(pkg))
    assert res.applies and not res.ok and "[not_applicable]" in res.notes
    spec.not_applicable["usecase"] = "The library has one call and no sequences of calls."
    res = black.run("usecase", spec, ctx_for(pkg))
    assert not res.applies and res.why_not.startswith("The library")


def test_oat_without_a_fit_is_not_applicable(pkg: Path) -> None:
    spec = load_spec(pkg / "qa" / "spec.toml")
    for fn in spec.functions:
        fn.params = fn.params[:1]
    res = black.run("oat", spec, ctx_for(pkg))
    assert not res.applies and "no standard orthogonal array" in res.why_not


def test_pairwise_rows_cover_each_function(pkg: Path) -> None:
    spec = load_spec(pkg / "qa" / "spec.toml")
    cases, _ = black.gen_pairwise(spec)
    from pgchangeling.qa.spec import representatives
    for fn in spec.functions:
        reps = [representatives(p) for p in fn.params]
        got = {tuple(c.args) for c in cases if c.fn == fn.target}
        for (i, ri), (j, rj) in itertools.combinations(enumerate(reps), 2):
            for a, b in itertools.product(ri, rj):
                assert any(len(g) > max(i, j) and g[i] == a and g[j] == b for g in got) or \
                    fn.params[j].optional


def test_pairs_covered_is_measured() -> None:
    assert black.pairs_covered([[0, 0], [1, 1]], [2, 2]) == (2, 4)
    rows = black.ipog([3, 2, 2])
    assert black.pairs_covered(rows, [3, 2, 2]) == (6 + 6 + 4, 16)


def test_pairwise_metric_reports_full_cover(pkg: Path) -> None:
    _, metric = black.gen_pairwise(load_spec(pkg / "qa" / "spec.toml"))
    assert metric.total > 0 and metric.hit == metric.total


def test_notes_render_one_bullet_per_line() -> None:
    from pgchangeling.qa.cli import render_markdown
    from pgchangeling.qa.model import QAReport, TechniqueResult
    rep = QAReport(techniques=[TechniqueResult(id="mutation", family="white",
                                               notes="5 mutants; score 60%\nnext")])
    md = render_markdown(rep)
    assert "- 5 mutants; score 60%\n- next" in md


def test_spec_values_can_be_written_as_json_for_null_and_big_integers(tmp_path: Path) -> None:
    # TOML has no null and stops at 64-bit integers; {"$json" = "..."} writes any JSON value.
    from pgchangeling.qa.spec import load_spec

    (tmp_path / "qa").mkdir()
    (tmp_path / "qa" / "spec.toml").write_text(
        '[package]\nname = "p"\n\n[[function]]\ntarget = "m:f"\n'
        '  [[function.param]]\n  name = "x"\n  nominal = { "$json" = "null" }\n'
        '    [[function.param.class]]\n    name = "big"\n'
        '    values = [{ "$json" = "18446744073709551616" }, [{ "$json" = "null" }, 1]]\n'
        '  [[function.errorguess]]\n  args = [{ "$json" = "[null, {\\"a\\": null}]" }]\n'
        '  [[function.errorguess]]\n  args = [{ "$json" = "1" , "other" = 2 }]\n',
        encoding="utf-8")
    spec = load_spec(tmp_path / "qa" / "spec.toml")
    p = spec.functions[0].params[0]
    assert p.nominal is None
    assert p.classes[0].values == [2**64, [None, 1]]
    assert spec.functions[0].errorguesses[0].args == [[None, {"a": None}]]
    # a table with other keys is an ordinary dict
    assert spec.functions[0].errorguesses[1].args == [{"$json": "1", "other": 2}]
