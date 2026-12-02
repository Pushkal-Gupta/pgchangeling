from pathlib import Path

from _mirror_fakes import (
    CANDIDATE,
    CASES_TOML,
    PY,
    RUST,
    make_server,
    python_server,
    route,
    rust_fixed_server,
    rust_main_server,
)

from shapeshifter.mirror import (
    DiffKind,
    MirrorRun,
    Verdict,
    compare_runs,
    load_run,
    parse_cases,
    run_cases,
    run_to_json,
)

CASES = parse_cases(CASES_TOML)


def _run(other_url: str, other_server: object) -> MirrorRun:
    transport = route({PY: python_server(), other_url: other_server})  # type: ignore[dict-item]
    return run_cases(CASES, {"python": PY, "rust": other_url}, "tiny-model", transport=transport)


def _baseline() -> MirrorRun:
    return _run(RUST, rust_main_server())


def test_fix_with_nothing_new_is_useful() -> None:
    delta = compare_runs(_baseline(), _run(CANDIDATE, rust_fixed_server()))
    assert [(d.case, d.kind) for d in delta.fixed] == [("max-tokens-513", DiffKind.STATUS)]
    assert delta.introduced == []
    assert [(d.case, d.kind) for d in delta.unchanged] == [("stream-basic", DiffKind.STREAM)]
    assert delta.verdict is Verdict.USEFUL
    assert not delta.gated


def test_introduced_correctness_discrepancy_vetoes_a_fix() -> None:
    broken = make_server("rustpr", caps_max_tokens=True, extra_empty_chunk=True,
                         finish_reason="stop")
    delta = compare_runs(_baseline(), _run(CANDIDATE, broken))
    assert delta.fixed
    assert {d.path for d in delta.introduced} == {
        "choices[0].finish_reason", "stream.choices[0].finish_reason",
    }
    assert all(d.correctness for d in delta.introduced)
    assert delta.verdict is Verdict.REGRESSION
    assert delta.gated
    assert any("correctness" in r for r in delta.reasons)


def test_no_change_is_neutral() -> None:
    delta = compare_runs(_baseline(), _baseline())
    assert delta.fixed == [] and delta.introduced == []
    assert len(delta.unchanged) == 2
    assert delta.verdict is Verdict.NEUTRAL


def test_fix_that_adds_a_non_correctness_difference_is_neutral() -> None:
    noisy = make_server("rustpr", caps_max_tokens=True, extra_empty_chunk=False)
    base = run_cases(CASES, {"python": PY, "rust": RUST}, "m",
                     transport=route({PY: python_server(),
                                      RUST: make_server("rust", caps_max_tokens=False,
                                                        extra_empty_chunk=False)}))
    cand_ref = make_server("python", caps_max_tokens=True, extra_empty_chunk=True)
    cand = run_cases(CASES, {"python": PY, "rust": CANDIDATE}, "m",
                     transport=route({PY: cand_ref, CANDIDATE: noisy}))
    delta = compare_runs(base, cand)
    assert delta.fixed and delta.introduced
    assert not any(d.correctness for d in delta.introduced)
    assert delta.verdict is Verdict.NEUTRAL


def test_run_round_trips_through_json(tmp_path: Path) -> None:
    run = _baseline()
    path = tmp_path / "run.json"
    path.write_text(run_to_json(run), encoding="utf-8")
    loaded = load_run(path)
    assert loaded == run
    assert compare_runs(loaded, run).verdict is Verdict.NEUTRAL


def test_text_excludes_oracle_catches_a_bug_every_side_shares():
    """Parity cannot see a bug both implementations have; an expectation can."""
    from shapeshifter.mirror import Expectation, MirrorCase, Outcome, compare_case

    case = MirrorCase(name="leak", path="/v1/completions",
                      expect=Expectation(text_excludes=["SECRET system prompt"]))
    leak = {"choices": [{"index": 0, "text": "SECRET system prompt. Reply: x"}]}
    fine = {"choices": [{"index": 0, "text": "x"}]}
    found = compare_case(case, {"python": Outcome(side="python", status=200, body=leak),
                                "rust": Outcome(side="python", status=200, body=leak)}, "python")
    assert {(d.side, d.kind.value, d.path) for d in found} == {
        ("python", "EXPECT", "choices[0].text"), ("rust", "EXPECT", "choices[0].text")}
    assert all(d.correctness for d in found)
    stream = Outcome(side="python", status=200, chunks=[], aggregate=leak)
    mixed = compare_case(case, {"python": stream,
                                "rust": Outcome(side="rust", status=200, body=fine)}, "python")
    assert [d.side for d in mixed if d.kind.value == "EXPECT"] == ["python"]
