"""The release gate: every technique present, and each ok or not applicable with a reason."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from pgchangeling.cli import app
from pgchangeling.qa.cli import build_report, merge, render_markdown, write_report
from pgchangeling.qa.model import (
    FAMILY_OF,
    TECHNIQUE_IDS,
    QAReport,
    TechniqueResult,
    gate,
    is_sentence,
)
from pgchangeling.qa.spec import Package, Spec


def all_ok() -> list[TechniqueResult]:
    return [TechniqueResult(id=t, family=FAMILY_OF[t], ok=True, cases=1, passed=1,
                            bar="all match") for t in TECHNIQUE_IDS]


def report(results: list[TechniqueResult]) -> QAReport:
    return QAReport(package="p", version="1", techniques=results)


def test_there_are_24_techniques_in_three_families() -> None:
    assert len(TECHNIQUE_IDS) == 24 == len(set(TECHNIQUE_IDS))
    assert {FAMILY_OF[t] for t in TECHNIQUE_IDS} == {"black", "white", "gray"}


def test_all_ok_passes() -> None:
    assert gate(report(all_ok())) == []


@pytest.mark.parametrize("tid", TECHNIQUE_IDS)
def test_a_missing_technique_fails(tid: str) -> None:
    rs = [r for r in all_ok() if r.id != tid]
    assert gate(report(rs)) == [f"{tid}: missing from the report"]


def test_a_failed_technique_fails() -> None:
    rs = all_ok()
    rs[0].ok = False
    assert gate(report(rs))[0].startswith("ep: did not meet its bar")


@pytest.mark.parametrize("why", ["", "n/a", "not needed", "   ", "no state"])
def test_not_applicable_without_a_sentence_fails(why: str) -> None:
    rs = all_ok()
    rs[3] = TechniqueResult.not_applicable("state", why)
    assert gate(report(rs)) == ["state: marked not applicable without a one-sentence reason"]


def test_not_applicable_with_a_reason_passes() -> None:
    rs = all_ok()
    rs[3] = TechniqueResult.not_applicable(
        "state", "The package's functions keep no state between calls.")
    assert gate(report(rs)) == []


def test_unknown_ids_fail() -> None:
    rs = [*all_ok(), TechniqueResult(id="vibes", family="gray", ok=True)]
    assert gate(report(rs)) == ["vibes: not a known technique id"]


def test_is_sentence() -> None:
    assert is_sentence("The port is a single script, not a package.")
    assert not is_sentence("not applicable")
    assert not is_sentence("Fine.")


def test_report_round_trips_the_contract(tmp_path: Path) -> None:
    spec = Spec(package=Package(name="p", version="1.0", upstream="u", upstream_version="2"))
    rep = build_report(spec, all_ok(), {"python": "3.12"})
    assert rep.verdict == "pass"
    write_report(tmp_path, rep)
    data = QAReport.model_validate_json((tmp_path / "report.json").read_text())
    assert data == rep
    assert set(data.model_dump()) == {"package", "version", "language", "upstream",
                                      "techniques", "tools", "verdict", "date"}
    assert set(data.techniques[0].model_dump()) == {
        "id", "family", "applies", "why_not", "side", "cases", "passed", "tape", "metric",
        "bar", "ok", "notes"}
    assert "Verdict: **pass**" in (tmp_path / "REPORT.md").read_text()


def test_merge_keeps_old_results() -> None:
    old = report(all_ok())
    new = [TechniqueResult(id="ep", family="black", ok=False)]
    merged = merge(old, new)
    assert len(merged) == 24 and merged[0].ok is False and merged[1].ok is True


def test_markdown_lists_gate_problems() -> None:
    rep = report(all_ok()[1:])
    assert "ep: missing from the report" in render_markdown(rep)


# --- the command ---------------------------------------------------------------------------

def _write(tmp_path: Path, results: list[TechniqueResult], verdict: str = "pass") -> Path:
    rep = report(results)
    rep.verdict = verdict  # type: ignore[assignment]
    p = tmp_path / "report.json"
    p.write_text(rep.model_dump_json())
    return p


def test_check_command_passes_a_good_report(tmp_path: Path) -> None:
    res = CliRunner().invoke(app, ["qa", "check", "--report", str(_write(tmp_path, all_ok()))])
    assert res.exit_code == 0, res.output
    assert "all 24 techniques pass the gate" in res.output


def test_check_command_fails_a_missing_technique(tmp_path: Path) -> None:
    p = _write(tmp_path, [r for r in all_ok() if r.id != "mcdc"])
    res = CliRunner().invoke(app, ["qa", "check", "--report", str(p)])
    assert res.exit_code == 1 and "mcdc: missing from the report" in res.output


def test_check_command_fails_a_reasonless_not_applicable(tmp_path: Path) -> None:
    rs = all_ok()
    rs[-1] = TechniqueResult.not_applicable("security", "")
    res = CliRunner().invoke(app, ["qa", "check", "--report", str(_write(tmp_path, rs))])
    assert res.exit_code == 1 and "security: marked not applicable" in res.output


def test_check_command_fails_without_a_report(tmp_path: Path) -> None:
    res = CliRunner().invoke(app, ["qa", "check", "--report", str(tmp_path / "none.json")])
    assert res.exit_code == 1


def test_check_command_fails_a_malformed_report(tmp_path: Path) -> None:
    p = tmp_path / "report.json"
    p.write_text('{"package": "p", "techniques": [{"id": "ep"}]}')
    res = CliRunner().invoke(app, ["qa", "check", "--report", str(p)])
    assert res.exit_code == 1 and "not a valid report" in res.output


def test_report_command_rewrites_markdown(tmp_path: Path) -> None:
    _write(tmp_path, all_ok(), verdict="fail")
    res = CliRunner().invoke(app, ["qa", "report", "--qa-dir", str(tmp_path)])
    assert res.exit_code == 0, res.output
    assert QAReport.model_validate_json((tmp_path / "report.json").read_text()).verdict == "pass"
    assert (tmp_path / "REPORT.md").exists()


def test_missing_tools_names_coverage_ruff_and_mypy(monkeypatch: pytest.MonkeyPatch) -> None:
    from pgchangeling.qa import cli as qcli

    monkeypatch.setattr(qcli, "_have_module", lambda name: False)
    monkeypatch.setattr(qcli.shutil, "which", lambda name: None)
    assert qcli.missing_tools("python") == ["coverage", "ruff", "mypy"]
    # the original is always Python, so coverage.py is needed whatever the port's language
    assert qcli.missing_tools("go") == ["coverage"]
    monkeypatch.setattr(qcli, "_have_module", lambda name: True)
    assert qcli.missing_tools("python") == []


def test_run_says_up_front_which_tool_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    from pgchangeling.qa import cli as qcli

    order: list[str] = []
    monkeypatch.setattr(qcli, "missing_tools", lambda language: ["coverage", "mypy"])
    monkeypatch.setattr(qcli, "run_all", lambda *a, **k: order.append("run") or [])
    monkeypatch.setattr(qcli, "write_report", lambda *a, **k: None)
    spec = Path(__file__).parent / "qa_fixture" / "qa" / "spec.toml"
    res = CliRunner().invoke(app, ["qa", "run", "--spec", str(spec)])
    assert res.exit_code == 0, res.output
    first = res.output.splitlines()[0]
    assert "coverage" in first and "mypy" in first
    assert "pip install 'pgchangeling[qa]'" in res.output
    assert "uv tool install 'pgchangeling[qa]'" in res.output
    assert order == ["run"]
