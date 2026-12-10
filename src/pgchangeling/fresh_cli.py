"""The `fresh` and `unicode-check` commands."""

from __future__ import annotations

import json
from pathlib import Path

import typer

from pgchangeling import Adapter
from pgchangeling.runner import runner_from

WRAP_HELP = "Command prefix that isolates the port (as for replay)"


def _adapter(command: list[str], timeout: float, wrap: str | None,
             keep_env: list[str]) -> Adapter:
    return Adapter(command, timeout_s=timeout, runner=runner_from(wrap), keep_env=keep_env)


def register(app: typer.Typer) -> None:
    @app.command("fresh")
    def fresh_cmd(
        spec: Path = typer.Argument(..., help="Spec file: FUNCTIONS, a list of Fn"),
        command: list[str] = typer.Argument(..., help="The port's adapter, after --"),
        out: Path | None = typer.Option(None, help="Write the full report as JSON"),
        seed: int | None = typer.Option(None, help="Seed for the random calls (default: "
                                                   "a new one, printed)"),
        calls_per_fn: int = typer.Option(2000, help="Random valid calls per function"),
        sweep: str = typer.Option("default", help="Code points for text parameters: none, "
                                                  "default (planes 0-3 and 14), full, or "
                                                  "HEX-HEX"),
        exact: bool = typer.Option(False, "--exact", help="Compare types and reprs, not "
                                                          "numbers within a tolerance"),
        explain: Path | None = typer.Option(None, help="JSON list of {fn, source?, kind?, "
                                                       "sub?, reason}: accepted groups"),
        layouts: int = typer.Option(4, help="Fresh processes that re-record a disagreeing "
                                            "call, to catch an original that varies"),
        min_calls: int = typer.Option(10_000, help="Fewest calls for a pass"),
        min_agreement: float = typer.Option(0.999, help="Lowest agreement for a pass"),
        only: list[str] = typer.Option([], help="Only this target (repeatable)"),
        timeout: float = typer.Option(30.0, help="Seconds to wait for each answer"),
        show: int = typer.Option(10, help="Disagreement groups to print"),
        wrap: str | None = typer.Option(None, help=WRAP_HELP),
        keep_env: list[str] = typer.Option([], help="Host environment variable to pass on"),
    ) -> None:
        """Test a port on fresh inputs: new seeds, the probe library and a code point
        sweep, recorded on the original in this Python. Exit 1 unless it passes."""
        from pgchangeling.fresh import FreshSettings, load_spec, run_fresh, summary

        accepted = json.loads(explain.read_text(encoding="utf-8")) if explain else []
        settings = FreshSettings(seed=seed, calls_per_fn=calls_per_fn, sweep=sweep,
                                 exact=exact, layouts=layouts, timeout=timeout,
                                 min_calls=min_calls, min_agreement=min_agreement,
                                 only=list(only))
        report = run_fresh(load_spec(spec), _adapter(command, timeout, wrap, keep_env),
                           settings, explanations=accepted)
        for line in summary(report, show):
            typer.echo(line)
        if out:
            out.write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
        raise typer.Exit(0 if report.verdict == "pass" else 1)

    @app.command("unicode-check")
    def unicode_cmd(
        spec: Path = typer.Argument(..., help="Spec file: FUNCTIONS, a list of Fn"),
        command: list[str] = typer.Argument(..., help="The port's adapter, after --"),
        out: Path | None = typer.Option(None, help="Write the full report as JSON"),
        sweep: str = typer.Option("default", help="none, default, full or HEX-HEX"),
        expect_unicode: str | None = typer.Option(None, help="The Unicode version the "
                                                             "reference Python must have"),
        readme: Path | None = typer.Option(None, help="The port's README, which must name "
                                                      "that Unicode version"),
        only: list[str] = typer.Option([], help="Only this target (repeatable)"),
        timeout: float = typer.Option(30.0, help="Seconds to wait for each answer"),
        show: int = typer.Option(10, help="Differences to print"),
        wrap: str | None = typer.Option(None, help=WRAP_HELP),
        keep_env: list[str] = typer.Option([], help="Host environment variable to pass on"),
    ) -> None:
        """Sweep code points through every text parameter and compare the port with this
        Python's Unicode. Exit 1 on any difference."""
        from pgchangeling.fresh import load_spec
        from pgchangeling.unicode_check import run_unicode_check, summary

        report = run_unicode_check(load_spec(spec), _adapter(command, timeout, wrap, keep_env),
                                   sweep=sweep, expect_unicode=expect_unicode, readme=readme,
                                   only=list(only) or None)
        for line in summary(report, show):
            typer.echo(line)
        if out:
            out.write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
        raise typer.Exit(0 if report.verdict == "pass" else 1)
