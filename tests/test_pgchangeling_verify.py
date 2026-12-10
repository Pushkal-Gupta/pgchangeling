"""PGchangeling's verification tools: coverage while recording, mutation by replay, and the
verification manifest."""

from __future__ import annotations

import json
import sys
import textwrap
from pathlib import Path

import pytest
from typer.testing import CliRunner

from pgchangeling import Call, load_tape, save_tape
from pgchangeling import manifest as mf
from pgchangeling import mutate as mu
from pgchangeling.__main__ import main as record_main
from pgchangeling.cli import app
from pgchangeling.cover import coverage_path

# --- coverage while recording ---------------------------------------------------------------

LIB = '''
def sign(x):
    if x > 0:
        return 1
    if x < 0:
        return -1
    return 0


def untouched(x):
    return x
'''
TESTS = '''
import {mod}

def test_sign():
    assert {mod}.sign(5) == 1
    assert {mod}.sign(-2) == -1
    assert {mod}.untouched(3) == 3
'''


def _project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mod: str) -> Path:
    (tmp_path / f"{mod}.py").write_text(LIB)
    (tmp_path / f"test_{mod}.py").write_text(TESTS.format(mod=mod))
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.chdir(tmp_path)
    sys.modules.pop(mod, None)
    return tmp_path / f"test_{mod}.py"


def test_coverage_path_sits_next_to_the_tape() -> None:
    assert coverage_path("shadow/suite.jsonl") == Path("shadow/suite.coverage.json")


def test_record_with_coverage_writes_branch_coverage_and_the_same_tape(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    test_file = _project(tmp_path, monkeypatch, "covlib")
    plain, measured = tmp_path / "plain.jsonl", tmp_path / "measured.jsonl"
    pytest_args = ["--", "-q", "-p", "no:cacheprovider", str(test_file)]
    assert record_main(["--tape", str(plain), "--target", "covlib:sign", *pytest_args]) == 0
    sys.modules.pop("covlib", None)
    sys.modules.pop("test_covlib", None)
    assert record_main(["--tape", str(measured), "--target", "covlib:sign", "--coverage",
                        *pytest_args]) == 0
    assert plain.read_bytes() == measured.read_bytes()
    assert not coverage_path(plain).exists()
    cov = json.loads(coverage_path(measured).read_text())
    assert cov["tool"].startswith("coverage.py ") and cov["tool"].endswith(" --branch")
    assert cov["scope"] == ["covlib"]
    f = cov["files"]["covlib.py"]
    # `return 0` never ran, and neither did `untouched`, which the tests call directly but
    # the tape does not hold.
    assert f["missing_lines"] == [7, 11]  # `def untouched` ran at import: line 10 counts
    assert f["missing_branches"] == [[5, 7]]
    assert cov["lines"] == f["lines"] and f["lines"][0] < f["lines"][1]
    assert cov["branches"][0] == 3 and cov["branches"][1] == 4


def test_record_with_coverage_needs_coverage_installed(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    test_file = _project(tmp_path, monkeypatch, "nocovlib")
    monkeypatch.setitem(sys.modules, "coverage", None)
    code = record_main(["--tape", str(tmp_path / "t.jsonl"), "--target", "nocovlib:sign",
                        "--coverage", "--", "-q", str(test_file)])
    assert code == 2
    assert "coverage.py" in capsys.readouterr().err
    assert not (tmp_path / "t.jsonl").exists()


# --- the lexer and the operators ------------------------------------------------------------

def _changes(src: str, lang: str) -> list[tuple[str, str, str]]:
    return [(m.operator, m.original, m.replacement) for m in mu.find_mutants(src, lang)]


def test_python_mutants_skip_comments_and_strings() -> None:
    src = textwrap.dedent('''
        def f(a, b, *args, **kw):  # a < b and True
            s = "x < y" + rb'1 + 2' + f"{a + 1}" + """
            a == b """
            if not a and b <= 2:
                return a - b * 3
            return a is not None or False
    ''')
    got = _changes(src, "python")
    assert ("arithmetic", "+", "-") in got
    assert ("not", "not ", "") in got
    assert ("logical", "and", "or") in got and ("logical", "or", "and") in got
    assert ("relational", "<=", "<") in got
    assert ("integer", "2", "3") in got and ("integer", "2", "1") in got
    assert ("integer", "3", "4") in got
    assert ("arithmetic", "-", "+") in got and ("arithmetic", "*", "/") in got
    assert ("boolean", "False", "True") in got
    assert ("not", "not ", "") in got
    # Nothing from the comment, the strings, or the unpacking stars.
    assert ("boolean", "True", "False") not in got
    assert ("relational", "<", "<=") not in got
    assert ("relational", "==", "!=") not in got
    assert sum(1 for g in got if g[1] == "*") == 1


def test_go_mutants_skip_runes_raw_strings_and_pointer_types() -> None:
    src = textwrap.dedent('''
        package x
        /* a < b */
        func f(p []*int, s string) bool {
            r := '<' // x > y
            t := `a == b`
            n := len(s) - 1
            for i := 0; i < n; i++ {
                if !ok && s[i] == '"' { return true }
            }
            return r != 'a' || t != "!"
        }
    ''')
    got = _changes(src, "go")
    assert ("relational", "<", "<=") in got
    assert ("arithmetic", "-", "+") in got
    assert ("integer", "1", "2") in got and ("integer", "0", "1") in got
    assert ("not", "!", "") in got
    assert ("logical", "&&", "||") in got and ("logical", "||", "&&") in got
    assert ("relational", "==", "!=") in got and ("relational", "!=", "==") in got
    assert ("boolean", "true", "false") in got
    assert ("relational", ">", ">=") not in got
    assert all(m[1] != "++" for m in got)


def test_rust_mutants_skip_generics_lifetimes_macros_and_raw_strings() -> None:
    src = textwrap.dedent('''
        #![allow(dead_code)]
        fn f<'a>(v: &'a Vec<u8>, n: usize) -> bool {
            let s = r#"a < "b" > c"#;
            let c = 'x';
            println!("{}", n);
            for i in 0..n { if v[i] > 3u8 && !s.is_empty() { return false; } }
            n * 2 >= 10
        }
    ''')
    got = _changes(src, "rust")
    assert ("relational", ">", ">=") in got
    assert ("integer", "3", "4") in got
    assert ("integer", "0", "1") in got
    assert ("not", "!", "") in got
    assert ("arithmetic", "*", "/") in got and ("relational", ">=", ">") in got
    assert ("boolean", "false", "true") in got
    assert sum(1 for g in got if g[0] == "not") == 1  # not the macro, not the attribute
    assert sum(1 for g in got if g[0] == "relational") == 2


def test_typescript_mutants_skip_templates_and_regex_literals() -> None:
    src = textwrap.dedent('''
        const re = /a<b|c>d/g;
        export function f(a: number, b: Array<string>): boolean {
          const t = `x ${a} < y`;
          if (a === 1 || b.length !== 0) { return a / 2 > 1; }
          return !b[0]! && false;
        }
    ''')
    got = _changes(src, "ts")
    assert ("relational", "===", "!==") in got and ("relational", "!==", "===") in got
    assert ("arithmetic", "/", "*") in got and ("relational", ">", ">=") in got
    assert ("logical", "||", "&&") in got and ("logical", "&&", "||") in got
    assert ("boolean", "false", "true") in got
    assert sum(1 for g in got if g[0] == "not") == 1
    assert sum(1 for g in got if g[0] == "relational") == 3


def test_apply_changes_one_place() -> None:
    src = "x = a < b\n"
    (m,) = mu.find_mutants(src, "python", "f.py")
    assert (m.line, m.col) == (1, 7)
    assert mu.apply(src, m) == "x = a <= b\n"


# --- mutate ---------------------------------------------------------------------------------

PORT = '''import json, sys


def add(a, b):
    return a + b


def bigger(a, b):
    return a > b


def countdown(n):
    while n > 0:
        n = n - 1
    return n


FNS = {"m:add": add, "m:bigger": bigger, "m:countdown": countdown}
for line in sys.stdin:
    req = json.loads(line)
    print(json.dumps({"result": FNS[req["fn"]](*req["args"])}), flush=True)
'''


def _port(tmp_path: Path) -> Path:
    root = tmp_path / "port"
    (root / "shadow").mkdir(parents=True)
    (root / "port.py").write_text(PORT)
    save_tape(root / "shadow" / "suite.jsonl", [
        Call(fn="m:add", args=[1, 2], result=3),
        Call(fn="m:bigger", args=[3, 2], result=True),
        Call(fn="m:countdown", args=[3], result=0)])
    # Only the boundary: a > b vs a >= b differs at 2, 2.
    save_tape(root / "shadow" / "edge.jsonl", [Call(fn="m:bigger", args=[2, 2], result=False)])
    return root


def _plan(root: Path, **kw: object) -> mu.Plan:
    return mu.Plan(root=root, files=["port.py"],
                   build=f"{sys.executable} -c \"import ast; ast.parse(open('port.py').read())\"",
                   replay=[sys.executable, "port.py"],
                   tapes=[Path("shadow/edge.jsonl"), Path("shadow/suite.jsonl")],
                   timeout_s=1.0, **kw)  # type: ignore[arg-type]


def test_mutate_kills_survives_times_out_and_leaves_the_original_alone(tmp_path: Path) -> None:
    root = _port(tmp_path)
    rep = mu.run(_plan(root))
    assert (root / "port.py").read_text() == PORT
    m = rep["mutation"]
    by = {(x["line"], x["original"], x["replacement"]): x for x in rep["mutants"]}
    assert by[(5, "+", "-")]["status"] == "killed"
    assert by[(5, "+", "-")]["killed_by"] == ["shadow/suite.jsonl"]
    # Only the edge tape holds a call at the boundary.
    assert by[(9, ">", ">=")]["killed_by"] == ["shadow/edge.jsonl"]
    # n - 1 -> n + 1 never ends.
    assert by[(14, "-", "+")]["status"] == "timeout"
    # n > 0 -> n >= 0 loops for ever too; 0 -> 1 survives on these inputs? no: ends at 1.
    assert by[(13, "0", "1")]["status"] == "killed"
    assert m["mutants"] == len(rep["mutants"])
    assert m["mutants"] == m["killed"] + m["survived"] + m["unviable"] + m["timeout"]
    assert m["driven_by"] == "tape replay only"
    assert m["by_tape"]["shadow/edge.jsonl"] >= 1
    assert m["score"] == round(m["killed"] / (m["killed"] + m["survived"]), 4)
    assert rep["baseline"]["shadow/suite.jsonl"] == {"calls": 3, "matched": 3}
    assert "sampled" not in m
    assert all(s["where"].startswith("port.py:") for s in m["survivors"])


def test_a_mutant_that_does_not_build_is_unviable(tmp_path: Path) -> None:
    root = tmp_path / "p"
    root.mkdir()
    (root / "a.py").write_text("x = not\n")
    (root / "b.py").write_text("y = 1\n")
    plan = mu.Plan(root=root, files=["a.py"],
                   build=f"{sys.executable} -c \"import ast; ast.parse(open('a.py').read())\"",
                   replay=[sys.executable, "-c", "pass"], tapes=[])
    with pytest.raises(RuntimeError, match="does not build"):
        mu.run(plan)


def test_mutate_samples_deterministically_and_runs_in_parallel(tmp_path: Path) -> None:
    root = _port(tmp_path)
    one = mu.run(_plan(root), sample=4, seed=3, operators=["relational", "arithmetic",
                                                             "integer"])
    two = mu.run(_plan(root), sample=4, seed=3, jobs=2,
                 operators=["relational", "arithmetic", "integer"])
    strip = [{k: v for k, v in x.items() if k != "seconds"} for x in one["mutants"]]
    assert strip == [{k: v for k, v in x.items() if k != "seconds"} for x in two["mutants"]]
    assert one["mutation"]["sampled"]["taken"] == 4
    assert one["mutation"]["sampled"]["seed"] == 3
    assert one["mutation"]["sampled"]["from"] > 4
    ids = [x["id"] for x in one["mutants"]]
    assert ids == sorted(ids, key=lambda i: (i.split(":")[0], int(i.split(":")[1]),
                                             int(i.split(":")[2])))


def test_cli_mutate_writes_the_report(tmp_path: Path) -> None:
    root = _port(tmp_path)
    out = tmp_path / "mut.json"
    res = CliRunner().invoke(app, [
        "mutate", "--root", str(root), "--src", "*.py", "--tape", "shadow/suite.jsonl",
        "--timeout", "2", "--operator", "arithmetic", "--out", str(out), "--",
        sys.executable, "port.py"])
    assert res.exit_code == 0, res.output
    assert "killed" in res.output and "shadow/suite.jsonl kills" in res.output
    rep = json.loads(out.read_text())
    assert rep["mutation"]["mutants"] == 2
    assert {x["status"] for x in rep["mutants"]} == {"killed", "timeout"}


# --- manifest -------------------------------------------------------------------------------

def test_the_schema_ships_and_validates() -> None:
    assert mf.SCHEMA_PATH.exists()
    assert mf.validate({"port": "x", "tapes": []}) == []
    bad = mf.validate({"tapes": [{"file": "a", "role": "nope", "sha256": "", "calls": "3"}],
                       "verified": "today"})
    text = "\n".join(bad)
    assert "missing 'port'" in text and "'nope' is not one of" in text
    assert "$.tapes[0].calls: expected integer" in text and "$.verified" in text


def test_manifest_write_then_check_then_catch_a_change(tmp_path: Path) -> None:
    root = _port(tmp_path)
    path = root / "shadow" / "verification.json"
    entries = mf.measure(root, [Path("shadow/suite.jsonl"), Path("shadow/edge.jsonl")],
                         command=[sys.executable, "port.py"])
    assert [(e["role"], e["calls"], e["matched"]) for e in entries] == [
        ("suite", 3, 3), ("edge", 1, 1)]
    mf.write(path, port="demo", tapes=entries, today="2026-12-03")
    doc = json.loads(path.read_text())
    assert doc["port"] == "demo" and doc["verified"] == "2026-12-03"
    # A person's notes survive a rewrite.
    doc["tapes"][0]["origin"] = "the library's tests"
    doc["divergences"] = [{"what": "w", "why": "y"}]
    path.write_text(json.dumps(doc))
    mf.write(path, port="demo", tapes=entries, today="2026-12-04")
    doc = json.loads(path.read_text())
    assert doc["tapes"][0]["origin"] == "the library's tests"
    assert doc["divergences"] == [{"what": "w", "why": "y"}]
    assert mf.check(path, root, command=[sys.executable, "port.py"]) == []

    save_tape(root / "shadow" / "edge.jsonl",
              [*load_tape(root / "shadow" / "edge.jsonl"), Call(fn="m:add", args=[1, 1],
                                                                result=3)])
    problems = mf.check(path, root, command=[sys.executable, "port.py"])
    assert "shadow/edge.jsonl: sha256 changed" in problems
    assert "shadow/edge.jsonl: 2 calls, the file says 1" in problems
    assert "shadow/edge.jsonl: 1 calls match, the file says 1" not in problems


def test_manifest_check_catches_a_matched_count_from_a_report(tmp_path: Path) -> None:
    root = _port(tmp_path)
    path = root / "shadow" / "verification.json"
    mf.write(path, port="demo", tapes=mf.measure(root, [Path("shadow/suite.jsonl")],
                                                 command=[sys.executable, "port.py"]))
    report = tmp_path / "r.json"
    report.write_text(json.dumps({"calls": 3, "match_rate": 2 / 3,
                                  "groups": [{"results": [{}]}]}))
    assert mf.check(path, root, reports={"suite.jsonl": report}) == [
        "shadow/suite.jsonl: 2 calls match, the file says 3"]


def test_manifest_merges_coverage_and_mutation_keeping_notes(tmp_path: Path) -> None:
    def cov(missing: list[int], branches: list[list[int]]) -> dict[str, object]:
        return {"tool": "coverage.py 7 --branch", "scope": ["m"],
                "lines": [10 - len(missing), 10], "branches": [4 - len(branches), 4],
                "files": {"m.py": {"lines": [10 - len(missing), 10],
                                   "branches": [4 - len(branches), 4],
                                   "missing_lines": missing,
                                   "missing_branches": branches}}}

    merged = mf.merge_coverage({"suite": cov([3, 4], [[3, 4], [5, -1]]),
                                "random": cov([4, 7], [[5, -1]])},
                               {"missed": ["line 4 is a guard"]})
    assert merged["lines"] == [9, 10] and merged["branches"] == [3, 4]
    assert merged["by_tape"]["suite"] == {"lines": [8, 10], "branches": [2, 4]}
    assert merged["missed"] == ["line 4 is a guard"]
    mut = mf.merge_mutation(
        {"mutants": 2, "survivors": [{"where": "a.go:3", "change": "'<' -> '<='"},
                                     {"where": "a.go:9", "change": "'1' -> '2'"}]},
        {"survivors": [{"where": "a.go:3", "change": "'<' -> '<='", "why": "equivalent"}]})
    assert mut["survivors"] == [
        {"where": "a.go:3", "change": "'<' -> '<='", "why": "equivalent"},
        {"where": "a.go:9", "change": "'1' -> '2'"}]


def test_cli_manifest_write_and_check(tmp_path: Path) -> None:
    root = _port(tmp_path)
    runner = CliRunner()
    res = runner.invoke(app, ["manifest", "write", "--root", str(root), "--port", "demo",
                              "--", sys.executable, "port.py"])
    assert res.exit_code == 0, res.output
    assert "shadow/suite.jsonl (suite): 3 calls, 3 matched" in res.output
    res = runner.invoke(app, ["manifest", "check", "--root", str(root)])
    assert res.exit_code == 0, res.output
    (root / "shadow" / "suite.jsonl").write_text(
        (root / "shadow" / "suite.jsonl").read_text().replace("[1,2]", "[1, 2]"))
    res = runner.invoke(app, ["manifest", "check", "--root", str(root)])
    assert res.exit_code == 1
    assert "shadow/suite.jsonl: sha256 changed" in res.output


def test_cli_manifest_wants_a_role_for_an_unnamed_tape(tmp_path: Path) -> None:
    root = _port(tmp_path)
    (root / "shadow" / "edge.jsonl").rename(root / "shadow" / "odd.jsonl")
    res = CliRunner().invoke(app, ["manifest", "write", "--root", str(root)])
    assert res.exit_code != 0
    res = CliRunner().invoke(app, ["manifest", "write", "--root", str(root),
                                   "--role", "odd.jsonl=edge"])
    assert res.exit_code == 0, res.output
    doc = json.loads((root / "shadow" / "verification.json").read_text())
    assert {t["role"] for t in doc["tapes"]} == {"edge", "suite"}
    assert "verified" not in doc  # nothing was replayed


# ---- equivalent mutants by identical build output (Trivial Compiler Equivalence) -----------

DEAD = "\n# dead\ndef unused(a, b):\n    return a * b + 1\n"
# The build keeps only the code above "# dead", as a compiler drops code nothing reaches.
STRIP = ("import pathlib; s = pathlib.Path('port.py').read_text(); "
         "pathlib.Path('out.bin').write_text(s.split('# dead')[0])")


def test_a_mutant_with_the_same_build_output_is_equivalent_and_not_scored(
        tmp_path: Path) -> None:
    root = _port(tmp_path)
    (root / "port.py").write_text(PORT + DEAD)
    plan = _plan(root, artifact="out.bin")
    plan.build = f'{sys.executable} -c "{STRIP}"'
    for jobs in (1, 2):
        rep = mu.run(plan, jobs=jobs)
        m = rep["mutation"]
        dead = [x for x in rep["mutants"] if x["line"] > PORT.count("\n")]
        assert dead and all(x["status"] == "equivalent" for x in dead)
        assert all(x["detail"] == "identical build output" for x in dead)
        live = [x for x in rep["mutants"] if x["line"] <= PORT.count("\n")]
        assert all(x["status"] != "equivalent" for x in live)
        assert m["equivalent"] == len(dead)
        assert m["equivalence"] == "by identical build output"
        assert m["score"] == round(m["killed"] / (m["killed"] + m["survived"]), 4)


def test_an_unreproducible_build_turns_equivalence_off_and_says_so(tmp_path: Path) -> None:
    root = _port(tmp_path)
    plan = _plan(root, artifact="out.bin")
    plan.build = (f"{sys.executable} -c \"import pathlib, time; "
                  f"pathlib.Path('out.bin').write_text(str(time.time_ns()))\"")
    m = mu.run(plan)["mutation"]
    assert m["equivalent"] == 0
    assert m["equivalence"].startswith("off: the unchanged port built twice gave different")


def test_without_an_artifact_nothing_is_called_equivalent(tmp_path: Path) -> None:
    m = mu.run(_plan(_port(tmp_path)))["mutation"]
    assert m["equivalent"] == 0 and m["equivalence"] == "off"


def test_cli_manifest_write_keeps_coverage_of_two_tapes_with_one_role(tmp_path: Path) -> None:
    # Two tapes with the role "edge" each have a coverage report; keyed by role, the second
    # replaced the first (found on the semver port, 9 December 2026). Keyed by file, both stay.
    root = _port(tmp_path)
    save_tape(root / "shadow" / "kill.jsonl", [Call(fn="m:bigger", args=[5, 1], result=True)])

    def cov(lines: int) -> dict[str, object]:
        return {"tool": "coverage.py 7 --branch", "scope": ["m"],
                "lines": [lines, 10], "branches": [1, 4],
                "files": {"m.py": {"lines": [lines, 10], "branches": [1, 4],
                                   "missing_lines": list(range(lines + 1, 11)),
                                   "missing_branches": [[1, 2], [3, 4], [5, -1]]}}}

    for name, lines in (("suite", 6), ("edge", 3), ("kill", 4)):
        (root / "shadow" / f"{name}.coverage.json").write_text(json.dumps(cov(lines)))
    res = CliRunner().invoke(app, ["manifest", "write", "--root", str(root), "--port", "demo",
                                   "--role", "kill.jsonl=edge", "--coverage"])
    assert res.exit_code == 0, res.output
    by_tape = json.loads((root / "shadow" / "verification.json").read_text())[
        "coverage"]["by_tape"]
    assert set(by_tape) == {"shadow/suite.jsonl", "shadow/edge.jsonl", "shadow/kill.jsonl"}
    assert by_tape["shadow/kill.jsonl"]["lines"] == [4, 10]


def test_merge_mutation_keeps_a_person_s_notes_beside_the_new_run() -> None:
    # A reviewed score and its rule are a person's notes; a new run's numbers replace the
    # old numbers but must not drop the notes (two ports lost them on 9 December 2026).
    old = {"mutants": 9, "score": 0.5, "reviewed_score": 1.0,
           "reviewed_score_rule": "(killed + timeouts) / (viable - equivalent)",
           "survivors": [{"where": "a.go:3", "change": "'<' -> '<='", "why": "equivalent"}]}
    new = {"mutants": 10, "score": 0.9,
           "survivors": [{"where": "a.go:3", "change": "'<' -> '<='"}]}
    out = mf.merge_mutation(new, old)
    assert out["mutants"] == 10 and out["score"] == 0.9
    assert out["reviewed_score"] == 1.0
    assert out["reviewed_score_rule"].startswith("(killed")
    assert out["survivors"][0]["why"] == "equivalent"


def test_mutate_survivors_carry_the_column_that_tells_twins_apart(tmp_path: Path) -> None:
    plan = _plan(_port(tmp_path))
    plan.tapes = [Path("shadow/edge.jsonl")]  # one call: plenty survive
    m = mu.run(plan)["mutation"]
    assert m["survivors"] and all(isinstance(s.get("col"), int) for s in m["survivors"])


def test_merge_mutation_matches_reasons_by_the_whole_mutant_not_the_line() -> None:
    # Two mutants on one line with the same change differ only in their column; matched by
    # file:line and change, the reason of one landed on the other (semver-ts, 10 December).
    twin = {"where": "py.ts:217", "change": "'0' -> '1'"}
    old = {"survivors": [{**twin, "col": 9, "why": "in tests: py.test.ts covers it"},
                         {**twin, "col": 30, "why": "equivalent: a bound never reached"}]}
    new = {"survivors": [{**twin, "col": 30}, {**twin, "col": 9}]}
    out = mf.merge_mutation(new, old)["survivors"]
    assert out == [{**twin, "col": 30, "why": "equivalent: a bound never reached"},
                   {**twin, "col": 9, "why": "in tests: py.test.ts covers it"}]


def test_merge_mutation_drops_an_old_reason_it_cannot_place_for_certain() -> None:
    twin = {"where": "py.ts:217", "change": "'0' -> '1'"}
    lone = {"where": "py.ts:50", "change": "'<' -> '<='"}
    # An old manifest without columns: a reason is carried only where one mutant fits it.
    old = {"survivors": [{**twin, "why": "equivalent: a"}, {**twin, "why": "in tests: b"},
                         {**lone, "why": "equivalent: c"}]}
    new = {"survivors": [{**twin, "col": 9}, {**twin, "col": 30}, {**lone, "col": 4}]}
    out = mf.merge_mutation(new, old)["survivors"]
    assert [s.get("why") for s in out] == [None, None, "equivalent: c"]
    # A reason for a mutant that has moved column is not given to its twin.
    old2 = {"survivors": [{**twin, "col": 12, "why": "equivalent: a"}]}
    assert "why" not in mf.merge_mutation({"survivors": [{**twin, "col": 9}]},
                                          old2)["survivors"][0]
