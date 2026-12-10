"""PGchangeling's quality checks after the 10 December audit: the blind review of surviving
mutants, the API coverage report, the README check and the release gate."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from pgchangeling import Call, save_tape
from pgchangeling import manifest as mf
from pgchangeling import mutate as mu
from pgchangeling import review as rv
from pgchangeling.cli import app

# --- a small port with one survivor of each kind -------------------------------------------

PORT = '''import json, sys

UNUSED = 1


def helper(x):
    return x * 2


def bigger(a, b):
    return a > b


def add(a, b):
    return a + b


def read(line):
    req = json.loads(line)
    if ", " not in line:
        req["args"] = [a * 1 for a in req["args"]]
    return req


FNS = {"m:add": add, "m:bigger": bigger}
for line in sys.stdin:
    req = read(line)
    print(json.dumps({"result": FNS[req["fn"]](*req["args"])}), flush=True)
'''
UNIT = '''import ast, pathlib
src = pathlib.Path("port.py").read_text()
ns = {}
exec(compile(ast.Module([n for n in ast.parse(src).body
                         if isinstance(n, (ast.FunctionDef, ast.Assign))], []), "port", "exec"), ns)
assert ns["helper"](2) == 4
'''


def _port(tmp_path: Path) -> Path:
    root = tmp_path / "port"
    (root / "shadow").mkdir(parents=True)
    (root / "port.py").write_text(PORT)
    (root / "test_port.py").write_text(UNIT)
    save_tape(root / "shadow" / "suite.jsonl", [
        Call(fn="m:add", args=[1, 2], result=3),
        Call(fn="m:bigger", args=[3, 2], result=True)])
    return root


def _plan(root: Path) -> mu.Plan:
    return mu.Plan(root=root, files=["port.py"],
                   build=f"{sys.executable} -c \"import ast; ast.parse(open('port.py').read())\"",
                   replay=[sys.executable, "port.py"], tapes=[Path("shadow/suite.jsonl")],
                   timeout_s=5.0)


def _rp(root: Path, **kw: object) -> rv.ReviewPlan:
    return rv.ReviewPlan(plan=_plan(root), tests=[f"{sys.executable} test_port.py"],
                         probes=60, **kw)  # type: ignore[arg-type]


def test_claim_classes() -> None:
    assert rv.claim_class("equivalent: same float") == "equivalent"
    assert rv.claim_class("equivalent under the replay: ...") == "equivalent"
    assert rv.claim_class("x", "unreachable") == "out of reach"
    assert rv.claim_class("a unit test in the #[cfg(test)] module", "unreachable") == "in tests"
    assert rv.claim_class("detected by shadow/slow/digest.jsonl") == "killed elsewhere"
    assert rv.claim_class("Not reachable by a replay") == "out of reach"
    assert rv.claim_class("a limit above which it answers unsupported") == "other"
    assert rv.claim_class(None) == "none"


def test_agreement_rules() -> None:
    assert rv.agreement("equivalent", "equivalent") == "agrees"
    assert rv.agreement("equivalent", "killed by tests") == "refuted"
    assert rv.agreement("equivalent", "out of reach") == "refuted"
    assert rv.agreement("out of reach", "out of reach") == "agrees"
    assert rv.agreement("out of reach", "killed by probe") == "refuted"
    assert rv.agreement("killed elsewhere", "killed by probe") == "agrees"
    assert rv.agreement("none", "equivalent") == "unexplained"
    assert rv.agreement("equivalent", "stale") == "stale"


def test_generated_calls_change_one_or_two_arguments_and_repeat_with_the_seed() -> None:
    calls = [Call(fn="m:add", args=[1, 2], result=3), Call(fn="m:x", args=["ab"], result=1)]
    one = rv.generate(calls, 20, seed=3)
    assert one == rv.generate(calls, 20, seed=3)
    assert len(one) == 20 and {c.fn for c in one} == {"m:add", "m:x"}
    for c in one:
        orig = next(x for x in calls if x.fn == c.fn)
        assert 1 <= sum(a != b for a, b in zip(c.args, orig.args, strict=True)) <= 2


def test_generated_calls_draw_on_the_probe_library_and_combine_two_changes() -> None:
    state = {"m:WORDS": ["sheep"]}
    calls = [Call(fn="m:camel", args=["ab", True], result="Ab"),
             Call(fn="m:singular", args=["cats"], result="cat", state=state)]
    got = rv.generate(calls, 5000)
    camel = [c.args for c in got if c.fn == "m:camel"]
    # A four-byte character first, with the other argument changed too.
    assert ["\U0001d400b", False] in camel
    words = [(c.args, c.state) for c in got if c.fn == "m:singular"]
    # A regex class added to a list the call's state holds, alone and with a new argument.
    assert (["cats"], {"m:WORDS": ["sheep", "[\\n]"]}) in words
    assert (["is"], {"m:WORDS": ["sheep", "[\\d]s"]}) in words


def test_generated_calls_reach_public_functions_no_tape_calls() -> None:
    from pgchangeling.fresh import Fn

    calls = [Call(fn="m:add", args=[1, 2], result=3)]
    got = rv.generate(calls, 200, functions=[Fn("m:shout", params=["str"])])
    shout = [c for c in got if c.fn == "m:shout"]
    assert shout and all(len(c.args) == 1 and isinstance(c.args[0], str) for c in shout)
    assert {"\U0001d400", "[\\d]", "\u0130"} <= {c.args[0] for c in shout}


def test_probes_spell_recorded_calls_as_the_replay_never_does() -> None:
    calls = [Call(fn="m:add", args=[1, 2], result=3)]
    kinds = {p.kind: p.line for p in rv.probes(calls, 5)}
    assert kinds["compact"] == '{"fn":"m:add","args":[1,2],"kwargs":{}}'
    assert kinds["keys reversed"].startswith('{"kwargs"')
    assert "utf-8" not in kinds  # pure ASCII: the same line as the replay's


def test_resolve_finds_a_survivor_by_place_and_change(tmp_path: Path) -> None:
    root = _port(tmp_path)
    found = rv.resolve(root, "port.py:11", "'>' -> '>='")
    assert [m.original for m in found] == [">"]
    assert rv.resolve(root, "port.py:11", "'<' -> '<='") == []
    assert rv.resolve(root, "gone.py:1", "'1' -> '0'") == []


def test_review_kills_by_probe_by_tests_and_finds_out_of_reach(tmp_path: Path) -> None:
    root = _port(tmp_path)
    rep = mu.run(_plan(root))
    survivors = [(s["where"], s["change"]) for s in rep["mutation"]["survivors"]]
    assert ("port.py:11", "'>' -> '>='") in survivors      # bigger(3, 2) cannot see it
    assert ("port.py:7", "'*' -> '/'") in survivors        # nothing calls helper
    assert ("port.py:21", "'1' -> '2'") in survivors       # only compact requests
    assert ("port.py:3", "'1' -> '2'") in survivors        # truly equivalent
    for jobs in (1, 2):
        out = rv.review(_rp(root), survivors, jobs=jobs)
        got = {(s["where"], s["change"]): s["verdict"] for s in out["survivors"]}
        assert got[("port.py:11", "'>' -> '>='")] == "killed by probe"
        assert got[("port.py:7", "'*' -> '/'")] == "killed by tests"
        assert got[("port.py:21", "'1' -> '2'")] == "out of reach"
        assert got[("port.py:3", "'1' -> '2'")] == "equivalent"
        assert (root / "port.py").read_text() == PORT
    assert out["review"]["blind"]
    assert out["review"]["source_sha256"] == rv.source_digest(root, ["port.py"])


def test_review_says_stale_for_a_mutant_no_longer_in_the_source(tmp_path: Path) -> None:
    root = _port(tmp_path)
    out = rv.review(_rp(root), [("port.py:11", "'<' -> '<='")])
    assert out["survivors"][0]["verdict"] == "stale"


def test_review_refuses_a_port_whose_own_tests_fail(tmp_path: Path) -> None:
    root = _port(tmp_path)
    with pytest.raises(RuntimeError, match="own tests fail"):
        rv.review(rv.ReviewPlan(plan=_plan(root), tests=["exit 3"]), [])


# A port with three mutants a probe changing one argument of a recorded call cannot reach,
# each a kind that survived the review of inflection 0.2.2: a buffer one byte too small for a
# four-byte first character (lib.rs:886 '4' -> '3'), an escape refused in a class of a word
# the state holds (lib.rs:176 removed '!'), and a case-insensitive digit class that matches
# 'i' (lib.rs:162 '==' -> '!='). `shout` has no tape call at all.
WIDE = r'''import json, re, sys

BUF = 4
WORDS = ["sheep"]


def camel(s, upper):
    if upper:
        return s[:1].upper() + s[1:]
    first = s[:1]
    if len(first.encode("utf-8")) > BUF:
        raise OverflowError("buffer")
    return first.lower() + s[1:]


def translate(pat):
    out, k, in_class, has_i = [], 0, False, False
    while k < len(pat):
        c = pat[k]
        if c == "\\" and k + 1 < len(pat):
            n = pat[k + 1]
            if in_class and n in "wds":
                out.append({"w": "a-zA-Z0-9_", "d": "0-9", "s": " \\t"}[n])
                has_i = has_i or n == "w"
            elif in_class and n.isalpha() and not n in "afnrtv":
                raise ValueError("bad escape")
            else:
                out.append("\\" + n)
            k += 2
            continue
        if c == "[":
            in_class, has_i = True, False
        elif c == "]" and in_class:
            out.append("i" if has_i else "")
            in_class = False
        out.append(c)
        k += 1
    return "".join(out)


def singular(word):
    for w in WORDS:
        if re.search(r"(?i)\b(%s)\Z" % translate(w), word):
            return word
    return word[:-1] if word.endswith("s") else word


def shout(s):
    return s.upper() + "!" * 1


FNS = {"m:camel": camel, "m:singular": singular, "m:shout": shout}
for line in sys.stdin:
    req = json.loads(line)
    if "state" in req:
        WORDS[:] = req["state"]["m:WORDS"]
    try:
        out = {"result": FNS[req["fn"]](*req["args"], **req["kwargs"])}
    except Exception as e:
        out = {"error": type(e).__name__}
    print(json.dumps(out), flush=True)
'''


def _wide_port(tmp_path: Path) -> tuple[Path, dict[str, tuple[str, str]]]:
    root = tmp_path / "wide"
    (root / "shadow").mkdir(parents=True)
    (root / "port.py").write_text(WIDE)
    state = {"m:WORDS": ["sheep"]}
    save_tape(root / "shadow" / "suite.jsonl", [
        Call(fn="m:camel", args=["ab", True], result="Ab"),
        Call(fn="m:singular", args=["cats"], result="cat", state=state),
        Call(fn="m:singular", args=["sheep"], result="sheep", state=state)])
    lines = WIDE.splitlines()

    def at(text: str) -> str:
        return f"port.py:{next(i for i, ln in enumerate(lines, 1) if text in ln)}"

    return root, {"buffer": (at("BUF = 4"), "'4' -> '3'"),
                  "equivalent": (at("BUF = 4"), "'4' -> '5'"),
                  "escape": (at("not n in"), "removed 'not'"),
                  "case": (at('n == "w"'), "'==' -> '!='"),
                  "unrecorded": (at('"!" * 1'), "'1' -> '2'")}


def test_wide_probes_kill_what_one_changed_argument_cannot(tmp_path: Path) -> None:
    from pgchangeling.fresh import Fn

    root, m = _wide_port(tmp_path)
    for key, (where, change) in m.items():
        assert rv.resolve(root, where, change), key
    rp = rv.ReviewPlan(plan=_plan(root), probes=20,
                       functions=[Fn("m:shout", params=["str"])])
    out = rv.review(rp, list(m.values()))
    got = {(s["where"], s["change"]): s for s in out["survivors"]}
    for key in ("buffer", "escape", "case", "unrecorded"):
        assert got[m[key]]["verdict"] == "killed by probe", (key, got[m[key]])
    assert got[m["equivalent"]]["verdict"] == "equivalent"
    assert (root / "port.py").read_text() == WIDE


def test_review_command_probes_the_functions_a_spec_lists(tmp_path: Path) -> None:
    root, m = _wide_port(tmp_path)
    (tmp_path / "spec.py").write_text(
        "from pgchangeling.fresh import Fn\nFUNCTIONS = [Fn('m:shout', params=['str'])]\n")
    where, change = m["unrecorded"]
    out = tmp_path / "review.json"
    res = CliRunner().invoke(app, [
        "review", "--root", str(root), "--src", "port.py", "--build", f"{sys.executable} -c pass",
        "--survivor", f"{where}={change}", "--functions", str(tmp_path / "spec.py"),
        "--generated", "400", "--out", str(out), "--", sys.executable, "port.py"])
    assert res.exit_code == 1, res.output  # reviewed, and no reason was written for it
    doc = json.loads(out.read_text())
    assert doc["survivors"][0]["verdict"] == "killed by probe"
    assert doc["review"]["probes"]["sent"]["generated"] == 400


def test_join_marks_wrong_equivalence_claims_and_scores_without_counting_them(
        tmp_path: Path) -> None:
    report = {"review": {"tool": "t"}, "survivors": [
        {"where": "a:1", "change": "c", "verdict": "killed by tests", "evidence": ""},
        {"where": "a:2", "change": "c", "verdict": "out of reach", "evidence": ""},
        {"where": "a:3", "change": "c", "verdict": "equivalent", "evidence": ""},
        {"where": "a:4", "change": "c", "verdict": "equivalent", "evidence": ""}]}
    claims = {("a:1", "c", None): {"why": "equivalent: same float", "class": "equivalent"},
              ("a:2", "c", None): {"why": "equivalent: a space", "class": "equivalent"},
              ("a:3", "c", None): {"why": "equivalent: dead", "class": "equivalent"}}
    out = rv.join(report, claims, {"killed": 6, "survived": 4})
    stands = [r["stands"] for r in out["survivors"]]
    assert stands == ["refuted", "refuted", "agrees", "unexplained"]
    s = out["review"]
    assert s["equivalence_claims"] == 3 and s["equivalence_refuted"] == 2
    assert s["refutation_rate"] == round(2 / 3, 4)
    # 2 equivalent by review leave the denominator; out of reach and killed by tests stay.
    assert s["reviewed_score"] == round(6 / (6 + 4 - 2), 4)


def test_claims_come_from_the_manifest_and_a_spec_file(tmp_path: Path) -> None:
    spec = tmp_path / "spec.toml"
    spec.write_text('[[survivor]]\nwhere = "src/json.rs:131"\nchange = "\'1\' -> \'2\'"\n'
                    'class = "equivalent"\nwhy = "the replay puts a space after a comma"\n')
    doc = {"mutation": {"survivors": [
        {"where": "src/value.rs:95", "change": "'1' -> '0'", "why": "equivalent: same float"},
        {"where": "src/x.rs:1", "change": "'1' -> '0'"}]}}
    got = rv.claims_from(doc, spec)
    assert got[("src/value.rs:95", "'1' -> '0'", None)]["class"] == "equivalent"
    assert got[("src/json.rs:131", "'1' -> '2'", None)]["class"] == "equivalent"
    assert ("src/x.rs:1", "'1' -> '0'", None) not in got


def test_review_command_writes_a_joined_report(tmp_path: Path) -> None:
    root = _port(tmp_path)
    rep = mu.run(_plan(root))
    surv = rep["mutation"]["survivors"]
    for s in surv:
        s["why"] = "equivalent: no call can tell"
    rep["mutation"]["survivors"] = surv
    mf.write(root / "shadow" / "verification.json", port="m",
             tapes=mf.measure(root, [Path("shadow/suite.jsonl")]), mutation=rep["mutation"])
    out = tmp_path / "review.json"
    res = CliRunner().invoke(app, [
        "review", "--root", str(root), "--src", "port.py",
        "--build", f"{sys.executable} -c pass", "--test", f"{sys.executable} test_port.py",
        "--probes", "60", "--out", str(out), "--", sys.executable, "port.py"])
    assert res.exit_code == 1, res.output  # claims were refuted
    assert "refuted" in res.output
    doc = json.loads(out.read_text())
    assert doc["review"]["equivalence_refuted"] >= 2
    assert doc["review"]["all_reviewed"] is True


# --- the API coverage report ----------------------------------------------------------------

from pgchangeling import apicover as ac  # noqa: E402

ORIGINAL = '''
__all__ = ["ordinal", "ordinalize", "naturaldelta", "Version", "VersionInfo", "LIMIT",
           "__version__"]
LIMIT = 3
__version__ = "1.0"


def ordinal(n):
    return "th"


def ordinalize(n):
    return f"{n}th"


def naturaldelta(s):
    return "a moment"


class Version:
    def bump(self):
        return self

    def to_tuple(self):
        return ()

    def __lt__(self, other):
        return False

    def __hash__(self):
        return 0

    def __mul__(self, other):
        return self

    def _private(self):
        return 1


VersionInfo = Version
'''

RUST = '''
/// pub fn not_this() in a comment
pub fn ordinal(n: i64) -> &'static str { "th" }
pub(crate) fn helper() {}
pub struct Version { major: u64, pub minor: u64 }
impl Version {
    pub fn bump(&self) -> Version { Version { major: self.major + 1 } }
    pub fn try_mul(&self, o: &Version) -> Result<Version, ()> { Err(()) }
    fn private_one(&self) {}
}
impl PartialOrd for Version {
    fn partial_cmp(&self, o: &Self) -> Option<std::cmp::Ordering> { None }
}
impl std::ops::Add<Version> for f64 { type Output = f64; fn add(self, v: Version) -> f64 { self } }
pub const LIMIT: u32 = 3;
'''

GO = '''package humanize
// func NaturalDelta(x int) string in a comment
func Ordinal(n int) string { return "th" }
func helper() {}
type Version struct {
	Major int
	minor int
}
func (v *Version) Bump() *Version { return v }
func (v Version) String() string { return "" }
'''

TS = '''export function ordinal(n: number): string { return "th"; }
export class Version {
  readonly major: number = 0;
  private hidden = 1;
  private secret(): void {}
  bump(): Version { return this; }
  static parse(s: string): Version { return new Version(); }
  constructor() {}
  toTuple(): number[] { if (true) { return []; } return []; }
}
export { ordinal as ordinalize };
'''


def _names(tmp_path: Path) -> list[dict[str, str]]:
    (tmp_path / "orig").mkdir(exist_ok=True)
    (tmp_path / "orig" / "origlib.py").write_text(ORIGINAL)
    return ac.original_names(sys.executable, ["origlib"], path=[str(tmp_path / "orig")])


def test_original_names_follow_all_and_list_class_members(tmp_path: Path) -> None:
    got = {(n["name"], n["kind"]) for n in _names(tmp_path)}
    assert got == {("ordinal", "function"), ("ordinalize", "function"),
                   ("naturaldelta", "function"), ("Version", "class"), ("LIMIT", "constant"),
                   ("Version.bump", "method"), ("Version.to_tuple", "method"),
                   ("Version.__lt__", "method"), ("Version.__hash__", "method"),
                   ("Version.__mul__", "method"),
                   ("VersionInfo", "alias")}


def test_port_api_reads_rust_go_and_typescript(tmp_path: Path) -> None:
    for name, text in (("lib.rs", RUST), ("lib.go", GO), ("lib.ts", TS)):
        (tmp_path / name).write_text(text)
    rust = ac.port_api(tmp_path, ["lib.rs"])
    assert set(rust.free) == {"ordinal", "version", "limit"}
    assert set(rust.members["version"]) == {"bump", "minor", "trymul"}
    assert "partialord" in rust.traits["version"] and "radd" in rust.traits["version"]
    go = ac.port_api(tmp_path, ["lib.go"])
    assert set(go.free) == {"ordinal", "version"}
    assert set(go.members["version"]) == {"bump", "string", "major"}
    ts = ac.port_api(tmp_path, ["lib.ts"])
    assert set(ts.free) == {"ordinal", "ordinalize", "version"}
    assert set(ts.members["version"]) == {"bump", "parse", "totuple", "major"}


def test_coverage_marks_ported_adapter_only_and_missing(tmp_path: Path) -> None:
    names = _names(tmp_path)
    (tmp_path / "lib.rs").write_text(RUST)
    api = ac.port_api(tmp_path, ["lib.rs"])
    calls = [Call(fn="origlib:ordinal", args=[1], result="st"),
             Call(fn="origlib:ordinalize", args=[1], result="1st")]
    rows = {r["name"]: r for r in ac.coverage(names, api, calls)}
    assert rows["ordinal"]["status"] == "ported" and rows["ordinal"]["via"] == "port"
    assert rows["ordinal"]["tape_calls"] == 1
    assert rows["ordinalize"]["via"] == "adapter"  # the tape calls it; no port function
    assert rows["naturaldelta"]["status"] == "missing"
    assert rows["Version.bump"]["status"] == "ported"
    assert rows["Version.__lt__"]["status"] == "ported"  # impl PartialOrd
    assert rows["Version.__mul__"]["status"] == "ported"  # try_mul, the fallible spelling
    assert rows["Version.to_tuple"]["status"] == "missing"
    assert rows["Version.__hash__"]["status"] == "missing"
    assert rows["VersionInfo"]["status"] == "ported"  # an alias of a ported class
    line = ac.summary_line(list(rows.values()))
    assert line.startswith("API coverage: 6 of 9 public callables of the original ported, "
                           "2 called by name on a tape")
    assert line.endswith("not ported: naturaldelta, Version.to_tuple, Version.__hash__")


def test_knockout_makes_the_function_fail_first() -> None:
    src = 'pub fn ordinal(n: i64) -> &\'static str { "{" }\n'
    out = ac.knockout(src, src.index("ordinal"), "rust")
    assert out is not None and out.startswith("pub fn ordinal(n: i64) -> &'static str { if ")
    assert out.endswith('"{" }\n')
    go = "func (v *V) Bump(a []int) (int, error) {\n\treturn 0, nil\n}\n"
    assert "panic" in (ac.knockout(go, go.index("Bump"), "go") or "")
    assert ac.knockout("pub fn f(x: u8);", 7, "rust") is None


LIBJS = '''export function ordinal(n) {
  return n % 10 === 1 ? "st" : "th";
}

export function pluralize(w) {
  return pluralizeWith(w, []);
}

export function pluralizeWith(w, extra) {
  return extra.includes(w) ? w : w + "s";
}
'''
ADAPTERJS = '''import { ordinal, pluralizeWith } from "./lib.js";
import * as readline from "node:readline";
const rl = readline.createInterface({ input: process.stdin });
rl.on("line", (line) => {
  const req = JSON.parse(line);
  const n = req.args[0];
  let out;
  try {
    if (req.fn === "m:pluralize") {
      out = { result: pluralizeWith(n, []) };
    } else {
      // a number goes through the library; text the adapter answers itself
      out = typeof n === "number" ? { result: ordinal(n) } : { result: "th" };
    }
  } catch (e) {
    out = { error: "RuntimeError" };
  }
  process.stdout.write(JSON.stringify(out) + "\\n");
});
'''


@pytest.mark.skipif(not __import__("shutil").which("node"), reason="needs node")
def test_adapter_logic_flags_answers_computed_without_the_port(tmp_path: Path) -> None:
    root = tmp_path / "jsport"
    (root / "shadow").mkdir(parents=True)
    (root / "lib.js").write_text(LIBJS)
    (root / "adapter.js").write_text(ADAPTERJS)
    (root / "package.json").write_text('{"type": "module"}')
    save_tape(root / "shadow" / "suite.jsonl", [
        Call(fn="m:ordinal", args=[1], result="st"), Call(fn="m:ordinal", args=[2],
                                                          result="th"),
        Call(fn="m:ordinal", args=["4"], result="th"),
        Call(fn="m:pluralize", args=["cat"], result="cats")])
    api = ac.port_api(root, ["lib.js"])
    names = [{"module": "m", "name": "ordinal", "kind": "function"},
             {"module": "m", "name": "pluralize", "kind": "function"}]
    calls = ac.load_calls(root, [Path("shadow/suite.jsonl")])
    rows = ac.coverage(names, api, calls)
    plan = mu.Plan(root=root, files=["lib.js"], build=None, replay=["node", "adapter.js"],
                   tapes=[Path("shadow/suite.jsonl")], timeout_s=10.0)
    logic = ac.adapter_logic(plan, api, rows, calls)
    assert logic == [
        {"name": "ordinal", "function": "lib.js: ordinal", "calls": 3, "matched_before": 3,
         "results_without_function": 1, "errors_without_function": 0, "through": "partial",
         "adapter_only_results": 1, "flag": True},
        # The adapter calls another library function: a bypass, not adapter logic.
        {"name": "pluralize", "function": "lib.js: pluralize", "calls": 1,
         "matched_before": 1, "results_without_function": 1, "errors_without_function": 0,
         "through": "bypass", "adapter_only_results": 0, "flag": False}]
    assert (root / "lib.js").read_text() == LIBJS


# --- the README check -----------------------------------------------------------------------

from pgchangeling import readme_check as rc  # noqa: E402

README = '''# port

A port, proved by replaying 1,000 calls recorded from the Python original.

```sh
cargo add port-rs@0.1.0
```

| Tape | Calls | Where | Match |
|---|---|---|---|
| `shadow/suite.jsonl` | 3 | the suite | 3 of 3 |

All tapes were recorded on Python 3.12.3. Python 3.12's Unicode 15.1 tables are used.

| | Mutants | Killed | Survived | Unviable | Timed out | Score |
|---|---|---|---|---|---|---|
| First | 10 | 5 | 5 | 0 | 0 | 50.0% |
| Last | 10 | 8 | 2 | 0 | 0 | 80.0% |

### Limitations

- The adapter answers `unsupported` for a float, list or dict where an item is expected.
- 12 mutants survive that a call could kill.
- `ordinal` and `Version.to_tuple` are not ported.
'''


def _readme_port(tmp_path: Path, readme: str = README) -> tuple[Path, dict[str, object]]:
    root = tmp_path / "port-rs"
    (root / "shadow").mkdir(parents=True)
    (root / "Cargo.toml").write_text('[package]\nname = "port-rs"\nversion = "0.1.1"\n')
    save_tape(root / "shadow" / "suite.jsonl", [
        Call(fn="m:f", args=["xé"], result=1), Call(fn="m:f", args=[[1.5]], result=2),
        Call(fn="m:f", args=[{"a": [1]}], result=3)])
    (root / "README.md").write_text(readme)
    doc: dict[str, object] = {
        "port": "port-rs", "upstream": {"python": "3.12.3"},
        "tapes": mf.measure(root, [Path("shadow/suite.jsonl")]),
        "mutation": {"mutants": 10, "killed": 7, "survived": 3, "unviable": 0, "timeout": 0,
                     "score": 0.7, "survivors": [
                         {"where": "a:1", "change": "x", "why": "equivalent: dead"}]}}
    for t in doc["tapes"]:  # type: ignore[attr-defined]
        t["matched"] = t["calls"]
    return root, doc


def test_readme_check_flags_each_stale_claim(tmp_path: Path) -> None:
    root, doc = _readme_port(tmp_path)
    found = rc.check(root, doc)
    by = {(f.check, f.line): f.problem for f in found}
    assert by[("tapes", 3)].startswith("1,000 calls; the tapes hold 3")
    assert by[("version", 6)] == "installs 0.1.0; the package is at 0.1.1"
    assert "Unicode 15.0; the README says 15.1" in by[("unicode", 13)]
    assert "killed 8 (the manifest: 7)" in by[("mutation", 18)]
    assert "score 80 (the manifest: 70)" in by[("mutation", 18)]
    assert by[("mutation", 23)].startswith("says 12 survive that a call could kill; the "
                                           "manifest has 0")
    assert "1 float, 2 list, 1 dict" in by[("unsupported", 22)]
    assert ("unicode", 0) in by  # non-ASCII text, and Unicode 15.0 is never named
    assert ("python", 0) not in by
    assert len(found) == 7


def test_readme_check_is_clean_when_the_claims_hold(tmp_path: Path) -> None:
    good = (README.replace("1,000", "3").replace("@0.1.0", "@0.1.1")
            .replace("15.1", "15.0")
            .replace("| Last | 10 | 8 | 2 | 0 | 0 | 80.0% |",
                     "| Last | 10 | 7 | 3 | 0 | 0 | 70.0% |")
            .replace("- The adapter answers `unsupported` for a float, list or dict where an "
                     "item is expected.\n", "")
            .replace("12 mutants", "0 mutants"))
    root, doc = _readme_port(tmp_path, good)
    assert rc.check(root, doc) == []


def test_readme_check_reads_prose_mutation_figures_and_other_pythons(tmp_path: Path) -> None:
    text = ("# p\n\nThe tapes were recorded on Python 3.14.7 and replayed.\n\n"
            "The final run (10 mutants): 7 killed, 3 survived, 0 unviable; the tool's score "
            "is 70.0%.\n")
    root, doc = _readme_port(tmp_path, text)
    found = {f.check: f for f in rc.check(root, doc)}
    assert "names Python 3.14.7 for recording" in found["python"].problem
    assert "mutation" not in found


def test_readme_names_check_uses_the_api_report(tmp_path: Path) -> None:
    root, doc = _readme_port(tmp_path)
    api = {"api": {"line": "API coverage: 1 of 4 public callables of the original ported"},
           "names": [
               {"name": "ordinal", "kind": "function", "status": "ported", "via": "port",
                "port": "src/lib.rs: ordinal"},
               {"name": "Version.to_tuple", "kind": "method", "status": "missing"},
               {"name": "naturaldelta", "kind": "function", "status": "missing"},
               {"name": "Version.__hash__", "kind": "method", "status": "missing"}]}
    got = [f.problem for f in rc.check(root, doc, api=api) if f.check == "names"]
    assert any("`ordinal` is named as not ported, but the port has it" in p for p in got)
    assert "`naturaldelta` is not ported, and no line says so" in got
    assert "`Version.__hash__` is not ported, and no line says so" in got
    assert not any("to_tuple" in p for p in got)
    assert any("generated API coverage line" in p for p in got)


def test_package_version_reads_the_manifest_files(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "package.json").write_text('{"version": "0.1.2"}')
    assert rc.package_version(tmp_path) == "0.1.2"


# --- the release gate and the ledger --------------------------------------------------------

from pgchangeling import release as rl  # noqa: E402


def _gated_port(tmp_path: Path) -> Path:
    """A port whose review, API report and README all hold."""
    root = _port(tmp_path)
    rep = mu.run(_plan(root))
    surv = rep["mutation"]["survivors"]
    out = rv.review(_rp(root), [(s["where"], s["change"]) for s in surv])
    verdict = {(s["where"], s["change"]): s["verdict"] for s in out["survivors"]}
    reasons = {"equivalent": "equivalent: no call can tell",
               "out of reach": "out of a replay's reach: only a compact request",
               "killed by tests": "out of a replay's reach: helper is not in the protocol",
               "killed by probe": "detected by shadow/extra.jsonl, run apart"}
    for s in surv:
        s["why"] = reasons[verdict[(s["where"], s["change"])]]
    rep["mutation"]["survivors"] = surv
    entries = mf.measure(root, [Path("shadow/suite.jsonl")], command=[sys.executable,
                                                                       "port.py"])
    mf.write(root / "shadow" / "verification.json", port="m", tapes=entries,
             mutation=rep["mutation"])
    (root / "shadow" / "review.json").write_text(json.dumps(out))
    api = {"api": {"files": ["port.py"], "source_sha256": rv.source_digest(root, ["port.py"]),
                   "line": "API coverage: 2 of 2 public callables of the original ported, "
                           "2 called by name on a tape", "adapter_logic_flags": []},
           "names": []}
    (root / "shadow" / "api.json").write_text(json.dumps(api))
    m = rep["mutation"]
    (root / "README.md").write_text(
        "# m\n\nAPI coverage: 2 of 2 public callables of the original ported, 2 called by "
        "name on a tape\n\n"
        f"The run: {m['killed']} killed, {m['survived']} survived, {m['unviable']} unviable.\n")
    return root


def test_release_gate_refuses_without_the_fresh_stage_and_allows_with_it(
        tmp_path: Path) -> None:
    root = _gated_port(tmp_path)
    v = rl.release_check(root)
    stages = {s["name"]: s["status"] for s in v["stages"]}
    assert stages == {"manifest": "pass", "fresh differential": "missing",
                      "blind review": "pass", "API coverage": "pass", "README check": "pass"}
    assert v["allowed"] is False
    assert rl.release_check(root, fresh_cmd="exit 0")["allowed"] is True
    assert rl.release_check(root, fresh_cmd="exit 1")["allowed"] is False
    (root / "shadow" / "fresh.json").write_text('{"verdict": "pass"}')
    assert rl.release_check(root)["allowed"] is True


def test_release_gate_fails_a_wrong_claim_a_stale_review_and_a_stale_readme(
        tmp_path: Path) -> None:
    root = _gated_port(tmp_path)
    (root / "shadow" / "fresh.json").write_text('{"verdict": "pass"}')
    doc = mf.load(root / "shadow" / "verification.json")
    doc["mutation"]["survivors"][0]["why"] = "equivalent: says the builder"
    first = doc["mutation"]["survivors"][0]
    rows = json.loads((root / "shadow" / "review.json").read_text())["survivors"]
    if next(r for r in rows if (r["where"], r["change"]) == (first["where"], first["change"])
            )["verdict"] != "equivalent":
        mf.dump(root / "shadow" / "verification.json", doc)
        stage = rl.review_stage(root, doc, root / "shadow" / "review.json")
        assert stage.status == "fail" and "refuted" in stage.detail
    doc["mutation"]["survivors"].append({"where": "port.py:99", "change": "x", "why": "y"})
    stage = rl.review_stage(root, doc, root / "shadow" / "review.json")
    assert "1 survivor(s) not reviewed" in stage.detail
    (root / "port.py").write_text(PORT + "\n")
    v = rl.release_check(root)
    stages = {s["name"]: s for s in v["stages"]}
    assert stages["blind review"]["status"] == "fail"
    assert "another source" in stages["blind review"]["detail"]
    assert stages["API coverage"]["status"] == "fail"
    (root / "README.md").write_text("# m\n\nThe run: 1 killed, 1 survived.\n")
    assert {s["name"]: s["status"] for s in rl.release_check(root)["stages"]}[
        "README check"] == "fail"


def test_ledger_records_releases_defects_and_the_pipeline_rate(tmp_path: Path) -> None:
    a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    with pytest.raises(ValueError, match="has not allowed"):
        rl.record_release(a, "a", "0.1.0")
    rl.record_check(a, {"port": "a", "version": "0.1.0", "allowed": True, "stages": []})
    rl.record_release(a, "a", "0.1.0")
    rl.record_release(b, "b", "0.1.0", gated=False)
    with pytest.raises(ValueError, match="no release"):
        rl.record_defect(b, "b", "9.9.9", "x")
    rl.record_defect(b, "b", "0.1.0", "ordinal('1'*4301) answers 'th'; Python raises")
    res = rl.pipeline([a, b])
    assert [p["reliable"] for p in res["ports"]] == [True, False]
    assert res["ports"][1]["releases_with_defects"] == 1
    assert res["reliable"] == 1 and res["of"] == 2
    lo, hi = res["wilson95"]
    assert 0.09 < lo < 0.1 and 0.9 < hi < 0.91
    assert rl.wilson(0, 0) == (0.0, 1.0)


def test_release_check_and_ledger_commands(tmp_path: Path) -> None:
    root = _gated_port(tmp_path)
    runner = CliRunner()
    res = runner.invoke(app, ["release-check", "--root", str(root), "--record"])
    assert res.exit_code == 1 and "release refused" in res.output
    assert "missing  fresh differential" in res.output
    res = runner.invoke(app, ["ledger", "release", "0.1.0", "--root", str(root)])
    assert res.exit_code == 1 and "has not allowed" in res.output
    res = runner.invoke(app, ["release-check", "--root", str(root), "--record",
                              "--fresh-cmd", "true"])
    assert res.exit_code == 0, res.output
    ledger = root / "shadow" / "ledger.jsonl"
    entries = rl.read_ledger(ledger)
    assert [e["allowed"] for e in entries] == [False, True]
    assert entries[1]["version"] is None  # the fixture port has no version file
    res = runner.invoke(app, ["ledger", "show", str(ledger)])
    assert "pipeline: 0 of 1 ports reliable" in res.output


@pytest.mark.skipif(not __import__("shutil").which("go"), reason="needs go")
def test_a_go_knockout_of_a_one_line_body_still_compiles(tmp_path: Path) -> None:
    import subprocess

    src = "package p\n\nfunc Ordinal(n int) string { return \"th\" }\n"
    out = ac.knockout(src, src.index("Ordinal"), "go")
    assert out is not None
    (tmp_path / "go.mod").write_text("module p\n\ngo 1.21\n")
    (tmp_path / "p.go").write_text(out)
    res = subprocess.run(["go", "build", "./..."], cwd=tmp_path, capture_output=True, text=True,
                         check=False)
    assert res.returncode == 0, res.stderr


def test_readme_names_check_reads_not_ported_only_where_it_is_said(tmp_path: Path) -> None:
    text = ("# p\n\nThe score counts mutants that were not equivalent; the 34 are "
            "`Version`'s `==`.\n\nThe crate has much this port lacks, such as `ordinal`.\n")
    root, doc = _readme_port(tmp_path, text)
    api = {"api": {}, "names": [{"name": "Version", "kind": "class", "status": "ported",
                                 "via": "port", "port": "src/lib.rs: Version"},
                                {"name": "ordinal", "kind": "function", "status": "ported",
                                 "via": "port", "port": "src/lib.rs: ordinal"}]}
    assert [f for f in rc.check(root, doc, api=api) if f.check == "names"] == []


def test_resolve_and_claims_use_the_column_when_the_manifest_has_it(tmp_path: Path) -> None:
    root = tmp_path / "p"
    root.mkdir()
    (root / "m.py").write_text("def f(a):\n    return a + 1 + 1\n", encoding="utf-8")
    both = rv.resolve(root, "m.py:2", "'1' -> '0'")
    assert len(both) == 2
    one = rv.resolve(root, "m.py:2", "'1' -> '0'", both[1].col)
    assert [m.col for m in one] == [both[1].col]
    doc = {"mutation": {"survivors": [
        {"where": "m.py:2", "change": "'1' -> '0'", "col": both[0].col, "why": "a unit test t"},
        {"where": "m.py:2", "change": "'1' -> '0'", "col": both[1].col,
         "why": "equivalent: x"}]}}
    claims = rv.claims_from(doc)
    assert claims[("m.py:2", "'1' -> '0'", both[1].col)]["class"] == "equivalent"
    assert claims[("m.py:2", "'1' -> '0'", both[0].col)]["class"] == "in tests"
    report = {"review": {}, "survivors": [
        {"where": "m.py:2", "change": "'1' -> '0'", "col": both[0].col,
         "verdict": "killed by tests", "evidence": ""},
        {"where": "m.py:2", "change": "'1' -> '0'", "col": both[1].col,
         "verdict": "equivalent", "evidence": ""}]}
    stands = [r["stands"] for r in rv.join(report, claims)["survivors"]]
    assert stands == ["agrees", "agrees"]


def test_review_skips_the_ledger_and_runs_spec_functions_in_parallel(tmp_path: Path) -> None:
    """Two failures on inflection 0.2.2 (2026-12-10): the default tape glob read
    shadow/ledger.jsonl as a tape, and `--functions` with `-j 2` crashed the workers, which
    could not unpickle the spec module loaded from its file."""
    root, m = _wide_port(tmp_path)
    (root / "shadow" / "ledger.jsonl").write_text(
        '{"version": "0.1.0", "verdict": "allowed", "stages": {}}\n')
    (tmp_path / "spec.py").write_text(
        "from pgchangeling.fresh import Fn\nFUNCTIONS = [Fn('m:shout', params=['str'])]\n")
    out = tmp_path / "review.json"
    res = CliRunner().invoke(app, [
        "review", "--root", str(root), "--src", "port.py", "--build", f"{sys.executable} -c pass",
        "--survivor", "{}={}".format(*m["unrecorded"]),
        "--survivor", "{}={}".format(*m["equivalent"]),
        "--functions", str(tmp_path / "spec.py"), "-j", "2",
        "--generated", "400", "--out", str(out), "--", sys.executable, "port.py"])
    assert out.is_file(), res.output
    verdicts = sorted(s["verdict"] for s in json.loads(out.read_text())["survivors"])
    assert verdicts == ["equivalent", "killed by probe"]
