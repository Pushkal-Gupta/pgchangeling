"""Branch coverage split into the whole modules and the code a port declares ported."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from pgchangeling import branches as br
from pgchangeling import manifest as mf
from pgchangeling import readme_check as rc
from pgchangeling import release as rl
from pgchangeling.__main__ import main as record_main
from pgchangeling.cli import app
from pgchangeling.cover import coverage_path

LIB = '''
def sign(x):
    if x > 0:
        return 1
    if x < 0:
        return -1
    return 0


def cli(argv):
    if argv:
        return 1
    return 0
'''
TESTS = '''
import {mod}

def test_sign():
    assert {mod}.sign(5) == 1
    assert {mod}.sign(-2) == -1
'''


def test_record_with_coverage_names_the_function_of_each_missed_branch(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "brlib.py").write_text(LIB)
    (tmp_path / "test_brlib.py").write_text(TESTS.format(mod="brlib"))
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.chdir(tmp_path)
    sys.modules.pop("brlib", None)
    tape = tmp_path / "t.jsonl"
    assert record_main(["--tape", str(tape), "--target", "brlib:sign", "--target", "brlib:cli",
                        "--coverage", "--", "-q", "-p", "no:cacheprovider",
                        str(tmp_path / "test_brlib.py")]) == 0
    cov = json.loads(coverage_path(tape).read_text())
    f = cov["files"]["brlib.py"]
    assert f["functions"] == {"<module>": [0, 0], "sign": [3, 4], "cli": [0, 2]}
    assert cov["missed_branches"] == [
        {"file": "brlib.py", "arc": [5, 7], "function": "sign"},
        {"file": "brlib.py", "arc": [11, 12], "function": "cli"},
        {"file": "brlib.py", "arc": [11, 13], "function": "cli"}]


MOD = '''import sys
if sys.version_info > (3,):
    X = 1


def deco(f):
    def wrapper(*a):
        if a:
            return f(*a)
        return None
    return wrapper


class C:
    def m(self, x):
        if x:
            return 1
        return 2
'''


def test_regions_come_from_the_original_source(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "m.py").write_text(MOD)
    (tmp_path / "pkg" / "__init__.py").write_text("")
    got = br.regions([tmp_path], ["pkg/m.py"])
    assert set(got) == {"pkg/m.py"}
    m = got["pkg/m.py"]
    assert m["deco"] == (0, set())
    assert m["deco.wrapper"] == (2, {(8, 9), (8, 10)})
    assert m["C.m"] == (2, {(16, 17), (16, 18)})
    assert m["<module>"][0] == 2
    with pytest.raises(ValueError, match="not found"):
        br.regions([tmp_path], ["pkg/gone.py"])


REGIONS: br.Regions = {
    "p/core.py": {"parse": (4, {(1, 2), (1, 3), (5, 6), (5, 7)}),
                  "Thing.extra": (2, {(10, 11), (10, -9)})},
    "p/cli.py": {"main": (2, {(3, 4), (3, 5)})},
}
MISSING = {"p/core.py": {(5, 7), (10, 11), (10, -9)}, "p/cli.py": {(3, 4), (3, 5)}}
TOTALS = {"p/core.py": 6, "p/cli.py": 2}
NOT_PORTED = [{"name": "p/cli.py", "why": "the command line"},
              {"name": "p/core.py:Thing.extra", "why": "no ported function calls it"}]


def test_split_gives_both_figures_and_names_each_miss_in_ported_code() -> None:
    out = br.split(MISSING, TOTALS, REGIONS, NOT_PORTED)
    assert out["whole"] == [3, 8]
    assert out["ported"] == {"branches": [3, 4], "of_whole": [3, 8], "missed": [
        {"where": "p/core.py:5->7", "function": "parse"}]}
    assert out["not_ported"] == [
        {"name": "p/cli.py", "why": "the command line", "branches": [0, 2]},
        {"name": "p/core.py:Thing.extra", "why": "no ported function calls it",
         "branches": [0, 2]}]
    assert out["unknown"] == []
    assert br.where("p/core.py", (10, -9)) == "p/core.py:10->exit"


def test_split_names_a_declaration_that_matches_nothing_and_refuses_a_bad_count() -> None:
    out = br.split(MISSING, TOTALS, REGIONS, [*NOT_PORTED, {"name": "p/core.py:nope",
                                                            "why": "x"}])
    assert out["unknown"] == ["p/core.py:nope"]
    with pytest.raises(ValueError, match="p/core.py: 7 branches"):
        br.split(MISSING, {**TOTALS, "p/core.py": 7}, REGIONS, NOT_PORTED)
    with pytest.raises(ValueError, match="p/core.py:20->21"):
        br.split({**MISSING, "p/core.py": {(20, 21)}}, TOTALS, REGIONS, NOT_PORTED)


def test_a_declared_function_the_api_report_says_is_ported_is_a_conflict() -> None:
    api = {"names": [{"name": "Thing.extra", "status": "ported", "via": "port"},
                     {"name": "main", "status": "missing"}]}
    assert br.conflicts(NOT_PORTED, api) == [
        "p/core.py:Thing.extra is declared not ported, but the API report says the port "
        "has Thing.extra"]
    assert br.conflicts(NOT_PORTED[:1], api) == []


def _block(verdicts: bool = True) -> dict[str, object]:
    missed: dict[str, object] = {"where": "p/core.py:5->7", "function": "parse"}
    if verdicts:
        missed |= {"verdict": "reachable", "why": "parse('x') takes it",
                   "call": "parse('x')"}
    return {"branches": [3, 8], "not_ported": [
        {"name": "p/cli.py", "why": "the command line", "branches": [0, 2]}],
        "ported": {"branches": [3, 4], "of_whole": [3, 8], "missed": [missed]}}


def test_problems_name_unjudged_misses_bad_verdicts_and_a_stale_split() -> None:
    assert br.problems(_block()) == []
    assert br.problems(_block(False)) == [
        "p/core.py:5->7 (parse): a missed branch in ported code has no verdict"]
    bad = _block()
    bad["ported"]["missed"][0]["verdict"] = "maybe"  # type: ignore[index]
    assert "verdict 'maybe'" in br.problems(bad)[0]
    stale = {**_block(), "branches": [4, 8]}
    assert "run `branches` again" in br.problems(stale)[0]
    assert br.line(_block()) == ("Branches run: 3 of 8 in the measured modules of the "
                                 "original, 3 of 4 in ported code.")


def test_merge_keeps_verdicts_by_place_and_drops_those_of_branches_now_run() -> None:
    old = [{"where": "a:1->2", "function": "f", "verdict": "unreachable", "why": "dead"},
           {"where": "a:3->4", "function": "f", "verdict": "reachable", "why": "x"}]
    new = [{"where": "a:1->2", "function": "f"}, {"where": "a:5->6", "function": "g"}]
    assert br.keep_verdicts(new, old) == [
        {"where": "a:1->2", "function": "f", "verdict": "unreachable", "why": "dead"},
        {"where": "a:5->6", "function": "g"}]


def _report(missing: list[list[int]], with_functions: bool = True) -> dict[str, object]:
    f: dict[str, object] = {"lines": [5, 6], "branches": [6 - len(missing), 6],
                            "missing_lines": [], "missing_branches": missing}
    rep: dict[str, object] = {"tool": "coverage.py 7 --branch", "scope": ["p"],
                              "lines": [5, 6], "branches": f["branches"], "files": {}}
    if with_functions:
        fn = {}
        for q, (total, arcs) in REGIONS["p/core.py"].items():
            fn[q] = [total - sum(1 for a in missing if tuple(a) in arcs), total]
        f["functions"] = fn
        rep["missed_branches"] = [
            {"file": "p/core.py", "arc": a, "function": next(
                q for q, (_, arcs) in REGIONS["p/core.py"].items() if tuple(a) in arcs)}
            for a in missing]
    rep["files"] = {"p/core.py": f}
    rep["branches"] = f["branches"]
    return rep


def test_manifest_merge_splits_reports_that_carry_functions_and_keeps_notes() -> None:
    old = {"not_ported": [{"name": "p/core.py:Thing.extra", "why": "no caller"}],
           "ported": {"missed": [{"where": "p/core.py:5->7", "function": "parse",
                                  "verdict": "reachable", "why": "parse('x')"}]}}
    reports = {"a": _report([[5, 7], [10, 11], [10, -9], [1, 3]]),
               "b": _report([[5, 7], [10, 11], [10, -9]])}
    out = mf.merge_coverage(reports, old)
    assert out["branches"] == [3, 6]
    assert out["not_ported"] == [{"name": "p/core.py:Thing.extra", "why": "no caller",
                                  "branches": [0, 2]}]
    assert out["ported"] == {"branches": [3, 4], "of_whole": [3, 6], "missed": [
        {"where": "p/core.py:5->7", "function": "parse", "verdict": "reachable",
         "why": "parse('x')"}]}
    assert mf.validate({"port": "p", "tapes": [], "coverage": out}) == []
    # reports from before functions were recorded: the person's notes stay, the split is
    # left for `branches --original` to redo
    out = mf.merge_coverage({"a": _report([[5, 7]], with_functions=False)}, old)
    assert out["not_ported"] == old["not_ported"] and out["ported"] == old["ported"]


ORIG_MOD = '''def parse(s):
    if s:
        return 1
    return 0


def main(argv):
    if argv:
        return 1
    return 0
'''


def _port_with_coverage(tmp_path: Path) -> tuple[Path, Path]:
    orig = tmp_path / "orig"
    (orig / "p").mkdir(parents=True)
    (orig / "p" / "__init__.py").write_text("")
    (orig / "p" / "core.py").write_text(ORIG_MOD)
    root = tmp_path / "port"
    (root / "shadow").mkdir(parents=True)
    (root / "shadow" / "suite.jsonl").write_text("")
    rep = {"tool": "coverage.py 7 --branch", "scope": ["p"], "lines": [7, 8],
           "branches": [1, 4], "files": {
               "p/__init__.py": {"lines": [0, 0], "branches": [0, 0], "missing_lines": [],
                                 "missing_branches": []},
               "p/core.py": {"lines": [7, 8], "branches": [1, 4], "missing_lines": [],
                             "missing_branches": [[2, 4], [8, 9], [8, 10]]}}}
    (root / "shadow" / "suite.coverage.json").write_text(json.dumps(rep))
    doc = {"port": "p", "tapes": [{"file": "shadow/suite.jsonl", "role": "suite",
                                   "sha256": "x", "calls": 0}],
           "coverage": {"tool": "coverage.py 7 --branch", "scope": ["p"], "lines": [7, 8],
                        "branches": [1, 4], "by_tape": {"suite": {"lines": [7, 8],
                                                                  "branches": [1, 4]}},
                        "not_ported": [{"name": "p/core.py:main", "why": "the CLI"}]}}
    mf.dump(root / "shadow" / "verification.json", doc)
    return root, orig


def test_branches_command_writes_the_split_and_fails_until_each_miss_is_judged(
        tmp_path: Path) -> None:
    root, orig = _port_with_coverage(tmp_path)
    runner = CliRunner()
    res = runner.invoke(app, ["branches", "--root", str(root), "--original", str(orig),
                              "--write"])
    assert res.exit_code == 1, res.output
    assert "1 of 4 in the measured modules" in res.output
    assert "1 of 2 in ported code" in res.output
    assert "p/core.py:2->4 (parse): a missed branch in ported code has no verdict" in res.output
    doc = mf.load(root / "shadow" / "verification.json")
    assert doc["coverage"]["ported"]["missed"] == [{"where": "p/core.py:2->4",
                                                    "function": "parse"}]
    assert doc["coverage"]["not_ported"][0]["branches"] == [0, 2]
    doc["coverage"]["ported"]["missed"][0] |= {"verdict": "reachable",
                                               "why": "parse('') takes it",
                                               "call": "parse('')"}
    mf.dump(root / "shadow" / "verification.json", doc)
    res = runner.invoke(app, ["branches", "--root", str(root), "--original", str(orig),
                              "--write"])
    assert res.exit_code == 0, res.output
    assert "reachable: parse('') takes it" in res.output
    assert mf.load(root / "shadow" / "verification.json")["coverage"]["ported"]["missed"][
        0]["call"] == "parse('')"
    api = {"names": [{"name": "main", "status": "ported", "via": "port"}]}
    (root / "shadow" / "api.json").write_text(json.dumps(api))
    res = runner.invoke(app, ["branches", "--root", str(root), "--original", str(orig)])
    assert res.exit_code == 1 and "the API report says the port has main" in res.output


def test_branches_command_refuses_a_whole_figure_it_cannot_reproduce(tmp_path: Path) -> None:
    root, orig = _port_with_coverage(tmp_path)
    doc = mf.load(root / "shadow" / "verification.json")
    doc["coverage"]["branches"] = [2, 4]
    mf.dump(root / "shadow" / "verification.json", doc)
    res = CliRunner().invoke(app, ["branches", "--root", str(root), "--original", str(orig)])
    assert res.exit_code == 2 and "the manifest says 2 of 4" in res.output


def test_readme_check_wants_both_branch_figures_and_a_verdict_for_each_miss(
        tmp_path: Path) -> None:
    root = tmp_path / "port"
    root.mkdir()
    cov = _block()
    doc = {"port": "p", "tapes": [], "coverage": cov}
    (root / "README.md").write_text("# p\n\nAll tapes ran 3 of 8 branches.\n")
    got = [f.problem for f in rc.check(root, doc) if f.check == "branches"]
    assert got == ["the README does not carry the generated branch line: 'Branches run: 3 of "
                   "8 in the measured modules of the original, 3 of 4 in ported code.'"]
    (root / "README.md").write_text("# p\n\n" + br.line(cov) + "\n")
    assert rc.check(root, doc) == []
    unjudged = {"port": "p", "tapes": [], "coverage": _block(False)}
    assert [f.problem for f in rc.check(root, unjudged)] == [
        "p/core.py:5->7 (parse): a missed branch in ported code has no verdict"]
    api = {"api": {}, "names": [{"name": "cli", "status": "missing", "kind": "function"}]}
    clash = {"port": "p", "tapes": [], "coverage": {**cov, "not_ported": [
        {"name": "p/core.py:parse", "why": "x", "branches": [0, 0]}]}}
    api["names"].append({"name": "parse", "status": "ported", "via": "port",
                         "kind": "function"})
    assert any("the API report says the port has parse" in f.problem
               for f in rc.check(root, clash, api=api))
    no_split = {"port": "p", "tapes": [], "coverage": {"branches": [3, 8]}}
    assert [f.problem for f in rc.check(root, no_split)] == [
        "the manifest has no branch figure for ported code; run `branches`"]


def test_release_gate_reports_both_branch_figures(tmp_path: Path) -> None:
    root = tmp_path / "port"
    (root / "shadow").mkdir(parents=True)
    doc = {"port": "p", "tapes": [], "coverage": _block()}
    mf.dump(root / "shadow" / "verification.json", doc)
    (root / "README.md").write_text("# p\n\n" + br.line(_block()) + "\n")
    v = rl.release_check(root)
    readme = next(s for s in v["stages"] if s["name"] == "README check")
    assert readme["status"] == "pass"
    assert "branches run: 3 of 8 whole, 3 of 4 in ported code" in readme["detail"]
