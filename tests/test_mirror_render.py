import json
from pathlib import Path

from _mirror_fakes import (
    CANDIDATE,
    CASES_TOML,
    PY,
    RUST,
    python_server,
    route,
    rust_fixed_server,
    rust_main_server,
)

from shapeshifter.mirror import (
    compare_runs,
    load_run,
    mirror_main,
    parse_cases,
    render_markdown,
    run_cases,
)


def _runs():  # type: ignore[no-untyped-def]
    cases = parse_cases(CASES_TOML)
    base = run_cases(cases, {"python": PY, "rust": RUST}, "tiny-model",
                     transport=route({PY: python_server(), RUST: rust_main_server()}))
    cand = run_cases(cases, {"python": PY, "rust": CANDIDATE}, "tiny-model",
                     transport=route({PY: python_server(), CANDIDATE: rust_fixed_server()}))
    return base, cand


def test_run_report_shows_evidence_and_is_ascii() -> None:
    base, _ = _runs()
    md = render_markdown(base)
    assert md.isascii()
    assert "## Case `max-tokens-513`" in md
    assert '"max_tokens": 513' in md
    assert "| `STATUS` |" in md
    assert "`400`" in md and "`200`" in md
    assert "cmpl-" not in md  # raw ids never reach the report


def test_delta_report_is_ascii() -> None:
    base, cand = _runs()
    md = render_markdown(compare_runs(base, cand))
    assert md.isascii()
    assert "Verdict: USEFUL" in md
    assert "## Fixed" in md and "## Introduced" in md


def test_report_survives_hostile_values() -> None:
    from shapeshifter.mirror import CaseResult, MirrorCase, Outcome
    from shapeshifter.mirror.compare import compare_case

    text = "a | b ` c \u2014 robust\nnext"
    case = MirrorCase(name="weird", path="/v1/completions", body={"prompt": text})
    outcomes = {
        "a": Outcome(side="a", status=200, body={"choices": [{"text": text}]}),
        "b": Outcome(side="b", status=200, body={"choices": [{"text": "plain"}]}),
    }
    base_run = _runs()[0]
    result = CaseResult(case=case, request_body=case.body, outcomes=outcomes,
                        discrepancies=compare_case(case, outcomes, "a"))
    run = base_run.model_copy(update={"results": [result], "sides": {"a": PY, "b": RUST},
                                      "reference": "a"})
    md = render_markdown(run)
    assert md.isascii()
    table_rows = [line for line in md.splitlines() if line.startswith("| `VALUE`")]
    assert len(table_rows) == 1
    assert table_rows[0].count(" | ") == 5


def test_mirror_main_writes_run_and_report(tmp_path: Path) -> None:
    cases_path = tmp_path / "cases.toml"
    cases_path.write_text(CASES_TOML, encoding="utf-8")
    transport = route({PY: python_server(), RUST: rust_main_server()})
    out = tmp_path / "out"
    run = mirror_main(cases_path, {"python": PY, "rust": RUST}, "tiny-model", out,
                      transport=transport)
    assert load_run(out / "run.json") == run
    assert json.loads((out / "run.json").read_text())["reference"] == "python"
    report = (out / "report.md").read_text(encoding="utf-8")
    assert report == render_markdown(run)
    assert report.isascii()
