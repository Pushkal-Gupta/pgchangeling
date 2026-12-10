"""The `pgchangeling` command: record a tape, replay it on a port, and run Mirror."""

from __future__ import annotations

import json
import math
import os
import sys
from pathlib import Path

import typer

from pgchangeling import Adapter, cluster, load_tape, match_rate, replay
from pgchangeling.fresh_cli import register as register_fresh
from pgchangeling.qa.cli import register as register_qa
from pgchangeling.runner import runner_from
from pgchangeling.verify_cli import register

app = typer.Typer(no_args_is_help=True,
                  help="PGchangeling: prove a port by replaying real calls on the new code.")
mirror_app = typer.Typer(no_args_is_help=True,
                         help="Mirror: differential runs across local HTTP servers.")
app.add_typer(mirror_app, name="mirror")
register(app)
register_qa(app)
register_fresh(app)

WRAP_HELP = ("Command prefix that isolates the program, e.g. \"bwrap --ro-bind / / --dev /dev "
             "--unshare-net --\" or \"docker run --rm -i image\". Without it the program runs "
             "as a plain subprocess: not a sandbox.")


@app.callback()
def _group() -> None:
    """Keep subcommands even when there are few."""


def _line(rate: float, total: int) -> str:
    if total == 0:
        return "The tape is empty. Nothing to replay yet."
    # Counted, not rounded: a headline must never say 100% while any call differs.
    matched = round(rate * total)
    head = f"{matched:,} of {total:,} calls match"
    if matched == total:
        return f"{head}."
    pct = f"{math.floor(rate * 10_000) / 100:.2f}%"
    if rate >= 0.99:
        return f"{head} ({pct}). Nearly there; check the stragglers."
    return f"{head} ({pct})."


@app.command("record")
def record_cmd(
    tape: Path = typer.Option(..., help="Where to write the tape (JSON lines)"),
    target: list[str] = typer.Option(..., help="module:qualname to record (repeatable)"),
    state: list[str] = typer.Option([], help="module:NAME of a global to keep with each "
                                             "call (repeatable)"),
    coverage: bool = typer.Option(False, "--coverage", help="Also measure branch coverage "
                                  "of the target modules inside recorded calls, into "
                                  "<tape>.coverage.json (needs the coverage extra)"),
    cover: list[str] = typer.Option([], help="Another module or package to measure with "
                                             "--coverage (repeatable)"),
    pytest_args: list[str] = typer.Argument(None, help="Arguments for pytest, after --"),
) -> None:
    """Record a tape while pytest runs.

    Run it with the target project's own Python, where the code under test is importable.
    """
    from pgchangeling.__main__ import main

    # As `python -m` does: the current directory is importable, so local targets resolve.
    if "" not in sys.path and os.getcwd() not in sys.path:
        sys.path.insert(0, os.getcwd())
    argv = ["--tape", str(tape)]
    for t in target:
        argv += ["--target", t]
    for s in state:
        argv += ["--state", s]
    if coverage:
        argv.append("--coverage")
    for c in cover:
        argv += ["--cover", c]
    raise typer.Exit(main([*argv, "--", *(pytest_args or [])]))


@app.command("replay")
def replay_cmd(
    tape: Path = typer.Argument(..., help="Tape from `pgchangeling record`"),
    command: list[str] = typer.Argument(..., help="The new implementation, after --"),
    out: Path | None = typer.Option(None, help="Write the full report as JSON"),
    timeout: float = typer.Option(30.0, help="Seconds to wait for each answer"),
    show: int = typer.Option(5, help="Mismatch groups to print"),
    wrap: str | None = typer.Option(None, help=WRAP_HELP),
    keep_env: list[str] = typer.Option([], help="Host environment variable to pass on "
                                                "(repeatable); secrets are never passed"),
    exact: bool = typer.Option(False, "--exact", help="Compare types and reprs (an int is "
                                                      "not a float), not within a tolerance"),
) -> None:
    """Replay TAPE on COMMAND (a JSON-lines program) and group what differs."""
    calls = load_tape(tape)
    adapter = Adapter(command, timeout_s=timeout, runner=runner_from(wrap), keep_env=keep_env)
    results = replay(calls, adapter, exact=exact)
    rate = match_rate(results)
    groups = cluster(results)
    typer.echo(_line(rate, len(results)))
    for g in groups[:show]:
        first = g.results[0]
        typer.echo(f"  {g.summary}: e.g. args {json.dumps(first.call.args)[:80]}"
                   f" {first.detail}".rstrip())
    if len(groups) > show:
        typer.echo(f"  and {len(groups) - show} more group(s)")
    if out:
        out.write_text(json.dumps({
            "calls": len(results), "match_rate": rate,
            "groups": [g.model_dump() for g in groups]}, indent=2) + "\n")
    raise typer.Exit(0 if rate == 1.0 else 1)


def _parse_sides(sides: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in sides:
        name, sep, url = item.partition("=")
        if not sep or not name or not url:
            raise typer.BadParameter(f"--side expects name=url, got {item!r}")
        out[name] = url
    return out


@mirror_app.command("run")
def mirror_run(
    cases: Path = typer.Option(..., help="Case file (TOML)"),
    model: str = typer.Option(..., help="Model name put in place of {model} in each body"),
    out: Path = typer.Option(Path("reports/mirror"), help="Directory for run.json and "
                                                          "report.md"),
    side: list[str] = typer.Option([], help="name=http://127.0.0.1:PORT, first is reference"),
    serve: Path | None = typer.Option(None, help="Server spec TOML: start the servers first"),
    tag: list[str] = typer.Option([], help="Only run cases carrying one of these tags"),
    timeout: float = typer.Option(120.0, help="Per-request timeout in seconds"),
    wrap: str | None = typer.Option(None, help=WRAP_HELP),
) -> None:
    """Send every case to every side and report where they disagree."""
    from pgchangeling.mirror import load_cases, render_markdown, run_cases, run_to_json
    from pgchangeling.mirror.serve import ServerPool, load_server_specs

    selected = load_cases(cases)
    if tag:
        selected = [c for c in selected if set(c.tags) & set(tag)]
    if not selected:
        raise typer.BadParameter("no cases selected")
    out.mkdir(parents=True, exist_ok=True)

    def go(sides: dict[str, str]) -> None:
        run = run_cases(selected, sides, model, timeout)
        (out / "run.json").write_text(run_to_json(run), encoding="utf-8")
        (out / "report.md").write_text(render_markdown(run), encoding="utf-8")
        n = sum(len(r.discrepancies) for r in run.results)
        bad = sum(1 for r in run.results if r.discrepancies)
        typer.echo(f"{len(run.results)} cases, {bad} with discrepancies ({n} total)")
        typer.echo(f"wrote {out / 'report.md'}")

    if serve:
        with ServerPool(load_server_specs(serve), runner=runner_from(wrap)) as pool:
            for name, secs in pool.startup_seconds.items():
                typer.echo(f"{name} up in {secs:.1f}s")
            go(pool.base_urls())
    else:
        if not side:
            raise typer.BadParameter("give --side name=url at least twice, or --serve")
        go(_parse_sides(side))


@mirror_app.command("delta")
def mirror_delta(baseline: Path, candidate: Path,
                 out: Path = typer.Option(Path("reports/mirror/delta.md"))) -> None:
    """Compare two saved runs: what a candidate fixed, introduced and left alone."""
    from pgchangeling.mirror import compare_runs, load_run, render_markdown

    delta = compare_runs(load_run(baseline), load_run(candidate))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_markdown(delta), encoding="utf-8")
    typer.echo(f"verdict {delta.verdict.value}; wrote {out}")
    if delta.verdict.value == "REGRESSION":
        raise typer.Exit(1)


def main() -> None:
    app(prog_name="pgchangeling")


if __name__ == "__main__":
    main()
