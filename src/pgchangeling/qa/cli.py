"""``pgchangeling qa``: run every release-testing technique, write the report, gate on it.

* ``qa run`` runs the techniques (all, or ``--only``) and writes ``qa/report.json`` and
  ``qa/REPORT.md``. A partial run keeps the results of the techniques it did not run.
* ``qa check`` exits non-zero unless all 24 technique ids are present and each is ``ok``,
  or marked not applicable with a reason of at least one sentence.
* ``qa report`` writes ``qa/REPORT.md`` again from ``qa/report.json``.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import importlib
import shlex
import shutil
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import typer

from pgchangeling.qa import black, gray
from pgchangeling.qa.model import (
    FAMILY_OF,
    TECHNIQUE_IDS,
    WHITE_IDS,
    QAContext,
    QAReport,
    TechniqueResult,
    Upstream,
    gate,
)
from pgchangeling.qa.mutation import mutation
from pgchangeling.qa.spec import Spec, load_spec

PART_B_IDS = tuple(i for i in WHITE_IDS if i != "mutation")
QA_INSTALL = ("pip install 'pgchangeling[qa]'  (or: uv tool install 'pgchangeling[qa]')")


def _have_module(name: str) -> bool:
    import importlib.util

    return importlib.util.find_spec(name) is not None


def missing_tools(language: str) -> list[str]:
    """The tools of the `qa` extra this interpreter lacks: coverage.py always (the original is
    Python), ruff and mypy when the port is Python too."""
    missing = [] if _have_module("coverage") else ["coverage"]
    if language.lower() in ("python", "py"):
        if not (shutil.which("ruff") or _have_module("ruff")):
            missing.append("ruff")
        if not _have_module("mypy"):
            missing.append("mypy")
    return missing


def port_argv(spec: Spec, override: str | None) -> list[str]:
    """The port command: ``--port-cmd`` or the spec's; a leading ``python`` means this
    interpreter."""
    argv = shlex.split(override) if override else [str(x) for x in spec.package.port_cmd]
    if argv and argv[0] in ("python", "python3"):
        argv[0] = sys.executable
    return argv


def collect_tools(spec: Spec) -> dict[str, str]:
    from importlib.metadata import PackageNotFoundError, version

    tools = {"python": sys.version.split()[0]}
    for dist in ("pgchangeling", "coverage", "pydantic"):
        with contextlib.suppress(PackageNotFoundError):
            tools[dist] = version(dist)
    probes = {"uv": ["uv", "--version"], "git": ["git", "--version"]}
    lang = spec.package.language
    if lang == "rust":
        probes["cargo"] = ["cargo", "--version"]
    elif lang == "node":
        probes |= {"node": ["node", "--version"], "npm": ["npm", "--version"]}
    elif lang == "go":
        probes["go"] = ["go", "version"]
    for name, argv in probes.items():
        if shutil.which(argv[0]):
            v = gray.tool_version(argv)
            if v:
                tools[name] = v
    return tools


def _white(spec: Spec, ctx: QAContext, wanted: set[str]) -> list[TechniqueResult]:
    """Part B's white-box runner, ``white.run(spec, ctx)``. If it is missing or fails, its
    techniques fail with the reason; they are never passed silently."""
    try:
        white: Any = importlib.import_module("pgchangeling.qa.white")
        results: list[TechniqueResult] = list(white.run(spec, ctx))
    except Exception as exc:  # report the failure in each technique
        return [TechniqueResult(id=t, family="white", ok=False,
                                notes=f"the white-box runner failed: "
                                      f"{type(exc).__name__}: {exc}")
                for t in PART_B_IDS if t in wanted]
    got = {r.id for r in results}
    out = [r for r in results if r.id in wanted and r.id in PART_B_IDS]
    out += [TechniqueResult(id=t, family="white", ok=False,
                            notes="the white-box runner returned no result for it")
            for t in PART_B_IDS if t in wanted and t not in got]
    return out


def run_all(spec: Spec, ctx: QAContext, only: Sequence[str] = (), *,
            jobs: int | None = None,
            progress: Callable[[str], None] | None = None) -> list[TechniqueResult]:
    wanted = set(only) or set(TECHNIQUE_IDS)
    bad = wanted - set(TECHNIQUE_IDS)
    if bad:
        raise typer.BadParameter(f"unknown technique id(s): {', '.join(sorted(bad))}")
    say = progress or (lambda _: None)
    out: list[TechniqueResult] = []

    def add(r: TechniqueResult) -> None:
        out.append(r)
        state = "n/a" if not r.applies else "ok" if r.ok else "FAIL"
        say(f"{r.id:<11} {state:<5} {r.passed}/{r.cases}")

    for tid in black.BLACK_RUN:
        if tid in wanted:
            add(spec_na(spec, tid) or black.run(tid, spec, ctx))
    if "pattern" in wanted:
        add(spec_na(spec, "pattern") or gray.pattern(spec, ctx))
    if wanted & set(PART_B_IDS):
        for r in _white(spec, ctx, wanted):
            add(r)
    if "mutation" in wanted:
        add(spec_na(spec, "mutation") or mutation(spec, ctx, jobs=jobs))
    replayed: dict[str, Any] | None = None
    if "regression" in wanted:
        r, replayed = gray.regression(spec, ctx)
        add(r)
    if "matrix" in wanted:
        add(spec_na(spec, "matrix") or gray.matrix(spec, ctx, replayed))
    if wanted & {"artifact", "security"}:
        with tempfile.TemporaryDirectory(prefix="pgchangeling-qa-") as tmp:
            work = Path(tmp)
            inst = None
            if "artifact" in wanted:
                res, inst = gray.artifact(spec, ctx, work)
                add(spec_na(spec, "artifact") or res)
            if "security" in wanted:
                if inst is None and not spec.not_applicable.get("artifact"):
                    inst = gray.build_and_install(spec, ctx, work)
                sec, tools = gray.security(spec, ctx, inst, work)
                ctx.tools.update(tools)
                add(spec_na(spec, "security") or sec)
    return out


def spec_na(spec: Spec, tid: str) -> TechniqueResult | None:
    """A technique the spec marks not applicable, with its reason. The gate still checks the
    reason is a sentence."""
    why = spec.not_applicable.get(tid)
    return TechniqueResult.not_applicable(tid, why) if why else None


def merge(old: QAReport | None, new: Sequence[TechniqueResult]) -> list[TechniqueResult]:
    by = old.by_id() if old else {}
    for r in new:
        by[r.id] = r
    return [by[t] for t in TECHNIQUE_IDS if t in by] + [
        r for k, r in by.items() if k not in TECHNIQUE_IDS]


def build_report(spec: Spec, results: Sequence[TechniqueResult],
                 tools: dict[str, str]) -> QAReport:
    rep = QAReport(package=spec.package.name, version=spec.package.version,
                   language=spec.package.language,
                   upstream=Upstream(package=spec.package.upstream,
                                     version=spec.package.upstream_version),
                   techniques=list(results), tools=dict(sorted(tools.items())),
                   date=dt.date.today().isoformat())
    rep.verdict = "pass" if not gate(rep) else "fail"
    return rep


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render_markdown(rep: QAReport) -> str:
    problems = gate(rep)
    lines = [f"# Release testing: {rep.package} {rep.version}", "",
             f"Port of {rep.upstream.package} {rep.upstream.version} to {rep.language}. "
             f"Verdict: **{rep.verdict}**, {rep.date}.", ""]
    if problems:
        lines += ["The gate does not pass:", ""] + [f"- {p}" for p in problems] + [""]
    lines += ["| Technique | Family | Result | Cases | Passed | Measure |",
              "|---|---|---|---:|---:|---|"]
    for t in rep.techniques:
        result = "not applicable" if not t.applies else "ok" if t.ok else "FAIL"
        measure = (f"{t.metric.name}: {t.metric.hit} of {t.metric.total}"
                   if t.metric.name else "")
        lines.append(f"| {t.id} | {t.family} | {result} | {t.cases} | {t.passed} | "
                     f"{_cell(measure)} |")
    lines += ["", "## Details", ""]
    for t in rep.techniques:
        lines.append(f"### {t.id}")
        lines.append("")
        if not t.applies:
            lines += [f"Not applicable: {t.why_not}", ""]
            continue
        if t.bar:
            lines.append(f"Bar: {t.bar}" + ("" if t.bar.rstrip()[-1:] in ".!?" else "."))
        if t.tape:
            lines.append(f"Tape: `{t.tape}`. Side: {t.side}.")
        lines.append("")
        sep = "\n" if "\n" in t.notes else "; "
        for n in [x.strip() for x in t.notes.split(sep) if x.strip()]:
            lines.append(f"- {n}")
        lines.append("")
    lines += ["## Tools", ""] + [f"- {k}: {v}" for k, v in rep.tools.items()] + [""]
    return "\n".join(lines)


def write_report(qa_dir: Path, rep: QAReport) -> None:
    qa_dir.mkdir(parents=True, exist_ok=True)
    (qa_dir / "report.json").write_text(rep.model_dump_json(indent=2) + "\n", encoding="utf-8")
    (qa_dir / "REPORT.md").write_text(render_markdown(rep), encoding="utf-8")


def load_report(qa_dir: Path) -> QAReport | None:
    p = qa_dir / "report.json"
    return QAReport.model_validate_json(p.read_text(encoding="utf-8")) if p.exists() else None


def register(app: typer.Typer) -> None:
    qa = typer.Typer(no_args_is_help=True,
                     help="Release testing: 24 techniques, a report, and a gate.")
    app.add_typer(qa, name="qa")

    @qa.command("run")
    def qa_run(
        spec_path: Path = typer.Option(Path("qa/spec.toml"), "--spec", help="The spec"),
        only: list[str] = typer.Option([], help="Only these technique ids (repeatable or "
                                                "comma-separated)"),
        port_cmd: str | None = typer.Option(None, help="Command that serves the port "
                                                       "(default: [package] port_cmd)"),
        seed: int = typer.Option(0, help="Seed for fuzzing"),
        fuzz_cases: int = typer.Option(200, help="Fuzz cases per function"),
        time_limit: float = typer.Option(1.0, help="Seconds a 100 KB adversarial input may "
                                                   "take"),
        install_tools: bool = typer.Option(False, "--install-tools", help="Fetch missing "
                                           "audit tools from their official registry"),
        jobs: int | None = typer.Option(None, "-j", "--jobs", help="Mutants run at once"),
    ) -> None:
        """Run the techniques and write qa/report.json and qa/REPORT.md."""
        spec = load_spec(spec_path)
        missing = missing_tools(spec.package.language)
        if missing:
            typer.echo(f"missing {', '.join(missing)}: the techniques that need them will "
                       f"fail. Install them with: {QA_INSTALL}")
        ids = [i.strip() for item in only for i in item.split(",") if i.strip()]
        ctx = QAContext(root=spec.root, port_cmd=port_argv(spec, port_cmd), seed=seed,
                        fuzz_cases=fuzz_cases, time_limit_s=time_limit,
                        install_tools=install_tools)
        results = run_all(spec, ctx, ids, jobs=jobs, progress=typer.echo)
        old = load_report(ctx.qa_dir) if ids else None
        tools = {**(old.tools if old else {}), **collect_tools(spec), **ctx.tools}
        rep = build_report(spec, merge(old, results), tools)
        write_report(ctx.qa_dir, rep)
        typer.echo(f"verdict {rep.verdict}; wrote {ctx.qa_dir / 'report.json'} and "
                   f"{ctx.qa_dir / 'REPORT.md'}")

    @qa.command("check")
    def qa_check(
        report: Path = typer.Option(Path("qa/report.json"), help="The report to check"),
    ) -> None:
        """Exit non-zero unless every technique is ok or not applicable with a reason."""
        if not report.exists():
            typer.echo(f"{report}: no report; run `pgchangeling qa run` first")
            raise typer.Exit(1)
        try:
            rep = QAReport.model_validate_json(report.read_text(encoding="utf-8"))
        except ValueError as exc:
            typer.echo(f"{report}: not a valid report: {exc}")
            raise typer.Exit(1) from exc
        problems = gate(rep)
        if rep.verdict == "pass" and problems:
            problems.insert(0, "the report says pass but the gate does not")
        for p in problems:
            typer.echo(p)
        if problems:
            raise typer.Exit(1)
        typer.echo(f"{rep.package} {rep.version}: all {len(TECHNIQUE_IDS)} techniques pass "
                   f"the gate")

    @qa.command("report")
    def qa_report(
        qa_dir: Path = typer.Option(Path("qa"), help="Folder with report.json"),
    ) -> None:
        """Write qa/REPORT.md (and refresh the verdict in qa/report.json)."""
        rep = load_report(qa_dir)
        if rep is None:
            typer.echo(f"{qa_dir / 'report.json'}: no report; run `pgchangeling qa run`")
            raise typer.Exit(1)
        rep.verdict = "pass" if not gate(rep) else "fail"
        write_report(qa_dir, rep)
        typer.echo(f"verdict {rep.verdict}; wrote {qa_dir / 'REPORT.md'}")


__all__ = ["FAMILY_OF", "build_report", "load_report", "merge", "missing_tools", "port_argv",
           "register",
           "render_markdown", "run_all", "write_report"]
