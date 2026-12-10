"""The fresh-input differential stage and the Unicode check.

A small original (`freshlib`) and a port of it in Python that can carry one of the defect
classes that broke real ports: no 4,300-digit limit, Unicode tables from another version,
dict keys reordered as JavaScript does, no recursion limit, an int for a whole float. The
stage must fail each defective port, name the cause and give a minimal reproducer, and pass
the faithful one.
"""

from __future__ import annotations

import json
import sys
import textwrap
from pathlib import Path

import pytest

from pgchangeling import Adapter
from pgchangeling.fresh import FreshSettings, load_spec, run_fresh, wilson
from pgchangeling.probes import probes_for, random_value
from pgchangeling.unicode_check import run_unicode_check

ORIGINAL = textwrap.dedent('''
    def ordinal(n):
        n = int(n)
        if 10 <= n % 100 <= 20:
            return "th"
        return {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")

    def upper(s):
        return s.upper()

    def show(d):
        return str(d)

    def depth(x):
        if not isinstance(x, list):
            return 0
        return 1 + max((depth(y) for y in x), default=0)

    def half(x):
        return x / 2
''')

# The port, in Python, with the defect named on its command line (or none).
PORT = textwrap.dedent('''
    import json, sys
    DEFECT = sys.argv[1] if len(sys.argv) > 1 else ""
    if DEFECT == "digits":
        sys.set_int_max_str_digits(0)

    def ordinal(n):
        n = int(n)
        if 10 <= n % 100 <= 20:
            return "th"
        return {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")

    def upper(s):
        if DEFECT == "unicode":  # a table from a newer Unicode: one unassigned code point
            s = s.replace("\\u0378", "X")
        return s.upper()

    def show(d):
        if DEFECT == "dictorder":  # integer-like keys first, as a JavaScript object does
            ints = [k for k in d if k.isdigit()]
            d = {k: d[k] for k in sorted(ints, key=int) + [k for k in d if not k.isdigit()]}
        return str(d)

    def depth(x):
        if DEFECT == "recursion":  # an explicit stack: no recursion limit
            best, stack = 0, [(x, 0)]
            while stack:
                node, d = stack.pop()
                if isinstance(node, list):
                    best = max(best, d + 1)
                    stack.extend((y, d + 1) for y in node)
            return best
        if not isinstance(x, list):
            return 0
        return 1 + max((depth(y) for y in x), default=0)

    def half(x):
        out = x / 2
        if DEFECT == "float" and out == int(out) and abs(out) < 2 ** 53:
            return int(out)
        return out

    FNS = {"freshlib:" + f.__name__: f for f in (ordinal, upper, show, depth, half)}
    for line in sys.stdin:
        req = json.loads(line)
        fn = FNS.get(req["fn"])
        if fn is None:
            out = {"unsupported": True}
        else:
            try:
                out = {"result": fn(*req["args"], **req["kwargs"])}
            except Exception as e:
                out = {"error": type(e).__name__}
        sys.stdout.write(json.dumps(out) + "\\n")
        sys.stdout.flush()
''')

SPEC = textwrap.dedent('''
    from pgchangeling.fresh import Fn

    FUNCTIONS = [
        Fn("freshlib:ordinal", params=["int|numstr"]),
        Fn("freshlib:upper", params=["str"]),
        Fn("freshlib:show", params=["dict"]),
        Fn("freshlib:depth", params=["list"]),
        Fn("freshlib:half", params=["int|float"]),
    ]
''')


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "freshlib.py").write_text(ORIGINAL)
    (tmp_path / "port.py").write_text(PORT)
    (tmp_path / "spec.py").write_text(SPEC)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    sys.modules.pop("freshlib", None)
    return tmp_path


def settings(**kw: object) -> FreshSettings:
    base: dict[str, object] = dict(seed=7, calls_per_fn=60, sweep="0-1000", min_calls=0,
                                   layouts=0, timeout=20.0)
    base.update(kw)
    return FreshSettings(**base)  # type: ignore[arg-type]


def port(world: Path, defect: str = "") -> Adapter:
    return Adapter([sys.executable, str(world / "port.py"), defect], timeout_s=20.0)


def test_wilson_interval() -> None:
    lo, hi = wilson(0, 0)
    assert (lo, hi) == (0.0, 1.0)
    lo, hi = wilson(44_147, 44_147)
    assert hi == 1.0 and 0.9999 < lo < 0.99992
    lo, hi = wilson(3, 6)
    assert round(lo, 3) == 0.188 and round(hi, 3) == 0.812


def test_the_probe_library_covers_the_edges_that_broke_ports() -> None:
    names = {p.name for p in probes_for("numstr")}
    assert "int-digit-limit" in names
    digits = [p.value for p in probes_for("numstr") if p.name == "int-digit-limit"]
    assert "1" * 4301 in digits and "1" * 4300 in digits
    floats = [p.value for p in probes_for("float")]
    assert any(repr(v) == "-0.0" for v in floats)
    assert {"dict-order"} <= {p.name for p in probes_for("dict")}
    assert {"recursion"} <= {p.name for p in probes_for("list")}
    assert {"whitespace", "unicode-digits"} <= {p.name for p in probes_for("str")}
    import random
    rng = random.Random(1)
    assert all(isinstance(random_value("int", rng), int) for _ in range(50))


def test_a_faithful_port_passes(world: Path) -> None:
    report = run_fresh(load_spec(world / "spec.py"), port(world), settings())
    assert report.verdict == "pass", report.reasons
    assert report.calls >= 5 * 60 and report.matched == report.calls
    assert report.reference["unicode"]
    assert set(report.calls_by_fn) == {f"freshlib:{f}" for f in
                                       ("ordinal", "upper", "show", "depth", "half")}
    assert report.sources["sweep"] > 0 and any(s.startswith("probe:") for s in report.sources)


def _group(report: object, fn: str) -> dict[str, object]:
    groups = [g for g in report.groups if g.fn == fn]  # type: ignore[attr-defined]
    assert groups, f"no disagreement found in {fn}"
    return groups[0].model_dump()  # type: ignore[no-any-return]


def test_no_digit_limit_is_caught_with_a_minimal_reproducer(world: Path) -> None:
    report = run_fresh(load_spec(world / "spec.py"), port(world, "digits"), settings())
    assert report.verdict == "fail"
    g = _group(report, "freshlib:ordinal")
    assert g["source"] == "probe:int-digit-limit" and not g["explained"]
    rep = g["reproducer"]
    assert rep["original"] == {"error": "ValueError"}
    arg = rep["args"][0]
    assert isinstance(arg, str) and sum(c.isdigit() for c in arg) == 4301


def test_a_different_unicode_table_is_caught_by_the_sweep(world: Path) -> None:
    report = run_fresh(load_spec(world / "spec.py"), port(world, "unicode"), settings())
    assert report.verdict == "fail"
    g = _group(report, "freshlib:upper")
    assert g["source"] == "sweep"
    assert g["reproducer"]["args"] == ["\u0378"]


def test_reordered_dict_keys_are_caught(world: Path) -> None:
    report = run_fresh(load_spec(world / "spec.py"), port(world, "dictorder"), settings())
    assert report.verdict == "fail"
    g = _group(report, "freshlib:show")
    rep = g["reproducer"]
    assert len(rep["args"][0]) == 2  # shrunk to two keys, one integer-like


def test_a_missing_recursion_limit_is_caught(world: Path) -> None:
    report = run_fresh(load_spec(world / "spec.py"), port(world, "recursion"), settings())
    assert report.verdict == "fail"
    g = _group(report, "freshlib:depth")
    assert g["source"] == "probe:recursion"
    assert g["reproducer"]["original"] == {"error": "RecursionError"}


def test_an_int_for_a_whole_float_fails_only_in_exact_mode(world: Path) -> None:
    tolerant = run_fresh(load_spec(world / "spec.py"), port(world, "float"), settings())
    assert tolerant.verdict == "pass", tolerant.reasons
    exact = run_fresh(load_spec(world / "spec.py"), port(world, "float"),
                      settings(exact=True))
    assert exact.verdict == "fail"
    assert _group(exact, "freshlib:half")["kind"] == "value"


def test_an_explained_disagreement_does_not_fail_the_stage(world: Path) -> None:
    explain = [{"fn": "freshlib:ordinal", "source": "probe:int-digit-limit",
                "reason": "the port documents that it reads any number of digits"}]
    report = run_fresh(load_spec(world / "spec.py"), port(world, "digits"),
                       settings(min_agreement=0.0), explanations=explain)
    assert report.verdict == "pass", report.reasons
    assert all(g.explained for g in report.groups)


def test_too_few_calls_fail_the_stage(world: Path) -> None:
    report = run_fresh(load_spec(world / "spec.py"), port(world),
                       settings(min_calls=10**9))
    assert report.verdict == "fail" and any("calls" in r for r in report.reasons)


def test_the_original_varying_with_memory_layout_is_explained(world: Path) -> None:
    (world / "varylib.py").write_text(textwrap.dedent('''
        def first(xs):
            return next(iter(set(xs)))
    '''))
    (world / "vspec.py").write_text(textwrap.dedent('''
        from pgchangeling.fresh import Fn

        def gen(rng):
            return [["apple", "pear", "plum", "fig", "kiwi"]], {}

        FUNCTIONS = [Fn("varylib:first", gen=gen)]
    '''))
    (world / "vport.py").write_text(textwrap.dedent('''
        import json, sys
        for line in sys.stdin:
            req = json.loads(line)
            sys.stdout.write(json.dumps({"result": sorted(req["args"][0])[0]}) + "\\n")
            sys.stdout.flush()
    '''))
    sys.modules.pop("varylib", None)
    rep = run_fresh(load_spec(world / "vspec.py"),
                    Adapter([sys.executable, str(world / "vport.py")]),
                    settings(calls_per_fn=5, sweep="none", layouts=12, min_agreement=0.0))
    # The original's answer depends on the hash seed; the port's answer is one of them.
    for g in rep.groups:
        assert g.explained and "varies" in g.reason
    assert rep.verdict == "pass", rep.reasons


def test_the_unicode_check_names_the_code_points_and_the_versions(world: Path) -> None:
    import unicodedata

    readme = world / "README.md"
    readme.write_text("Reference: Python 3 with Unicode 0.0.\n")
    rep = run_unicode_check(load_spec(world / "spec.py"), port(world, "unicode"),
                            sweep="0-1000", readme=readme)
    assert rep.verdict == "fail"
    diff = [d for d in rep.differences if d["fn"] == "freshlib:upper"]
    assert [d["code_point"] for d in diff] == ["U+0378"]
    assert diff[0]["unassigned_in_reference"] is True
    assert any("README" in r for r in rep.reasons)
    readme.write_text(f"Reference: Unicode {unicodedata.unidata_version}.\n")
    ok = run_unicode_check(load_spec(world / "spec.py"), port(world),
                           sweep="0-1000", readme=readme,
                           expect_unicode=unicodedata.unidata_version)
    assert ok.verdict == "pass", ok.reasons
    wrong = run_unicode_check(load_spec(world / "spec.py"), port(world), sweep="0-1000",
                              expect_unicode="1.1.0")
    assert wrong.verdict == "fail" and any("1.1.0" in r for r in wrong.reasons)


def test_cli_fresh_writes_a_report_and_exits_by_verdict(world: Path) -> None:
    from typer.testing import CliRunner

    from pgchangeling.cli import app

    out = world / "fresh.json"
    res = CliRunner().invoke(app, [
        "fresh", str(world / "spec.py"), "--seed", "3", "--calls-per-fn", "30",
        "--sweep", "0-300", "--min-calls", "0", "--layouts", "0", "--out", str(out),
        "--", sys.executable, str(world / "port.py"), "digits"])
    assert res.exit_code == 1, res.output
    data = json.loads(out.read_text())
    assert data["verdict"] == "fail" and data["seed"] == 3
    assert "Wilson" in res.output and "int-digit-limit" in res.output


# How a tape is recorded: the targets wrapped by the Recorder, called from a script's top
# level (caller 0) or from a function the script calls (caller 1, as a `main()` does). The
# search for the deepest n the recorded call survives runs at that level.
SEARCH = textwrap.dedent('''
    lo, hi = 1, 5000
    while lo < hi:
        mid = (lo + hi + 1) // 2
        try:
            deeplib.down(mid)
            lo = mid
        except RecursionError:
            hi = mid - 1
''')


def _recorded_limit(world: Path, caller: int) -> int:
    import subprocess

    if caller:
        body = "def main():\n" + textwrap.indent(SEARCH, "    ") + "    return lo\n"
        body += "with Recorder(['deeplib:down']):\n    print(main())\n"
    else:
        body = "with Recorder(['deeplib:down']):\n" + textwrap.indent(SEARCH, "    ")
        body += "print(lo)\n"
    script = "from pgchangeling import Recorder\nimport deeplib\n" + body
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                         check=True, cwd=world)
    return int(out.stdout)


@pytest.mark.parametrize("caller", [0, 1])
def test_recording_meets_the_recursion_limit_where_the_recorder_does(
        world: Path, caller: int) -> None:
    """Every tape is recorded through the Recorder, whose wrapper is one frame under the
    caller; fresh records through the same wrapper at the same depth, so a call at the
    boundary gets the tape's answer, not a top-level call's."""
    (world / "deeplib.py").write_text(
        "def down(n):\n    return 0 if n == 0 else 1 + down(n - 1)\n")
    top = _recorded_limit(world, caller)
    sys.modules.pop("deeplib", None)
    from pgchangeling.fresh import record

    def deep() -> list[object]:  # called from a deeper stack: the answer must not change
        return record([("deeplib:down", [top - 1], {}), ("deeplib:down", [top], {}),
                       ("deeplib:down", [top + 1], {})], caller_frames=caller)

    def deeper(k: int) -> list[object]:
        return deeper(k - 1) if k else deep()

    for calls in (deep(), deeper(30)):
        below, ok, over = calls
        assert below is not None and below.result == top - 1  # type: ignore[attr-defined]
        assert ok is not None and ok.result == top  # type: ignore[attr-defined]
        assert over is not None and over.error == "RecursionError"  # type: ignore[attr-defined]


def test_a_spec_states_how_deep_its_tapes_were_recorded(world: Path) -> None:
    (world / "deep_spec.py").write_text(SPEC + "\nCALLER_FRAMES = 1\n")
    assert load_spec(world / "deep_spec.py").caller_frames == 1
    assert load_spec(world / "spec.py").caller_frames == 0
