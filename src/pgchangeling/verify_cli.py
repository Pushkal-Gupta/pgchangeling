"""The verification commands, `mutate` and `manifest write|check`, added to a Typer app."""

from __future__ import annotations

import glob
import json
import sys
from pathlib import Path

import typer

from . import manifest as mf
from . import mutate as mu
from .cover import coverage_path


def _globs(root: Path, patterns: list[str]) -> list[str]:
    out: set[str] = set()
    for pat in patterns:
        hits = glob.glob(pat, root_dir=root, recursive=True)
        if not hits and not any(ch in pat for ch in "*?["):
            raise typer.BadParameter(f"{pat}: no such file under {root}")
        out |= {Path(h).as_posix() for h in hits if (root / h).is_file()}
    return sorted(out)


def _pairs(items: list[str], what: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep or not key or not value:
            raise typer.BadParameter(f"{what} expects name=value, got {item!r}")
        out[key] = value
    return out


# Files under shadow/ that are not tapes: the release ledger (`release-check --record`).
NOT_TAPES = frozenset({"ledger.jsonl"})


def _tapes(root: Path, tape: list[str]) -> list[Path]:
    found = [Path(p) for p in _globs(root, tape or ["shadow/*.jsonl"])]
    if not tape:  # the default glob; a tape named on purpose is always read
        found = [p for p in found if p.name not in NOT_TAPES]
    if not found:
        raise typer.BadParameter(f"no tapes found under {root}")
    return found


OPERATOR_HELP = "Only these operators (repeatable): " + ", ".join(mu.OPERATORS)


def register(app: typer.Typer) -> None:
    manifest_app = typer.Typer(no_args_is_help=True,
                               help="shadow/verification.json: write it, or check it still "
                                    "holds.")
    app.add_typer(manifest_app, name="manifest")
    from .qc_cli import register as register_qc

    register_qc(app)

    @app.command("mutate")
    def mutate_cmd(
        command: list[str] = typer.Argument(..., help="The port's replay program, after --; "
                                                      "it runs in a copy of the tree"),
        src: list[str] = typer.Option(..., help="Source file or glob to mutate, relative to "
                                                "--root (repeatable)"),
        exclude: list[str] = typer.Option([], help="Glob of files not to mutate (repeatable)"),
        root: Path = typer.Option(Path("."), help="The port's tree; it is copied, never "
                                                  "changed"),
        build: str | None = typer.Option(None, help="Shell command that builds the port in "
                                                    "the copy; a failure makes the mutant "
                                                    "unviable"),
        tape: list[str] = typer.Option([], help="Tape or glob, relative to --root "
                                                "(repeatable; default shadow/*.jsonl)"),
        timeout: float = typer.Option(10.0, help="Seconds to wait for each answer"),
        build_timeout: float = typer.Option(300.0, help="Seconds a build may take"),
        jobs: int = typer.Option(1, "-j", "--jobs", help="Mutants to run at once"),
        sample: int | None = typer.Option(None, help="Run only this many mutants, picked "
                                                     "with --seed"),
        seed: int = typer.Option(0, help="Seed for --sample"),
        operator: list[str] = typer.Option([], help=OPERATOR_HELP),
        link: list[str] = typer.Option([], help="Directory to link into each copy instead "
                                                "of copying it, e.g. node_modules"),
        ignore: list[str] = typer.Option([".git"], help="File or directory name never "
                                                        "copied (repeatable)"),
        artifact: str | None = typer.Option(None, help="A file the build writes, relative to "
                                                        "--root: a mutant whose build gives "
                                                        "the same bytes is equivalent and not "
                                                        "scored (needs --build; checked by "
                                                        "building the unchanged port twice)"),
        out: Path | None = typer.Option(None, help="Write the full report as JSON"),
        list_only: bool = typer.Option(False, "--list", help="Print the mutants and stop"),
    ) -> None:
        """Mutate the port one change at a time and count the mutants the tapes catch."""
        root = root.resolve()
        files = sorted(set(_globs(root, src)) - set(_globs(root, exclude)))
        if not files:
            raise typer.BadParameter("--src matched no files")
        bad = [o for o in operator if o not in mu.OPERATORS]
        if bad:
            raise typer.BadParameter(f"unknown operator(s): {', '.join(bad)}")
        plan = mu.Plan(root=root, files=files, build=build, replay=list(command),
                       tapes=_tapes(root, tape), timeout_s=timeout,
                       build_timeout_s=build_timeout, link=list(link), ignore=list(ignore),
                       artifact=artifact)
        if list_only:
            every = [m for m in mu.discover(plan) if m.operator in (operator or mu.OPERATORS)]
            for m in mu.choose(every, sample, seed):
                typer.echo(f"{m.file}:{m.line}:{m.col} {m.operator} {m.change}")
            return
        done = [0]

        def progress(o: mu.Outcome) -> None:
            done[0] += 1
            if done[0] % 25 == 0:
                print(f"  {done[0]} mutant(s) run", file=sys.stderr, flush=True)

        try:
            rep = mu.run(plan, sample=sample, seed=seed, jobs=jobs,
                         operators=operator or mu.OPERATORS, progress=progress)
        except RuntimeError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(2) from exc
        m = rep["mutation"]
        score = "n/a" if m["score"] is None else f"{m['score'] * 100:.1f}%"
        typer.echo(f"{m['mutants']} mutant(s): {m['killed']} killed, {m['survived']} "
                   f"survived, {m['unviable']} unviable, {m['timeout']} timed out, "
                   f"{m['equivalent']} equivalent; score {score}")
        if m["equivalence"] != "off" or artifact:
            typer.echo(f"  equivalence: {m['equivalence']}")
        if "sampled" in m:
            typer.echo(f"  sampled {m['sampled']['taken']} of {m['sampled']['from']} "
                       f"(seed {m['sampled']['seed']})")
        for t, n in m["by_tape"].items():
            typer.echo(f"  {t} kills {n}")
        for s in m["survivors"][:10]:
            typer.echo(f"  survived: {s['where']} {s['change']}")
        if len(m["survivors"]) > 10:
            typer.echo(f"  and {len(m['survivors']) - 10} more survivor(s)")
        if out:
            out.write_text(json.dumps(rep, indent=2) + "\n", encoding="utf-8")

    @manifest_app.command("write")
    def manifest_write(
        command: list[str] = typer.Argument(None, help="Replay program, after --, to count "
                                                       "the matched calls"),
        root: Path = typer.Option(Path("."), help="The port's tree"),
        file: Path = typer.Option(Path("shadow/verification.json"),
                                  help="The manifest, relative to --root"),
        tape: list[str] = typer.Option([], help="Tape or glob (repeatable; default "
                                                "shadow/*.jsonl)"),
        role: list[str] = typer.Option([], help="tape=role when the name does not say "
                                                "(suite, random, holdout, edge, fuzz)"),
        report: list[str] = typer.Option([], help="tape=report.json from `replay --out`, "
                                                  "instead of replaying"),
        port: str | None = typer.Option(None, help="The port's slug (default: the "
                                                   "directory name)"),
        coverage: bool = typer.Option(False, "--coverage", help="Merge <tape>.coverage.json "
                                                                "files next to the tapes"),
        mutation: Path | None = typer.Option(None, help="A report from `mutate --out`"),
        timeout: float = typer.Option(30.0, help="Seconds to wait for each answer"),
    ) -> None:
        """Measure each tape and write the manifest, keeping what a person wrote."""
        root = root.resolve()
        tapes = _tapes(root, tape)
        try:
            entries = mf.measure(root, tapes, roles=_pairs(role, "--role"),
                                 command=command or None,
                                 reports={k: Path(v) for k, v in _pairs(report,
                                                                        "--report").items()},
                                 timeout_s=timeout)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
        covs: dict[str, dict[str, object]] = {}
        if coverage:
            for entry in entries:
                cp = coverage_path(root / entry["file"])
                if cp.exists():
                    # by file: two tapes may share a role
                    covs[entry["file"]] = json.loads(cp.read_text(encoding="utf-8"))
            if not covs:
                raise typer.BadParameter("--coverage: no <tape>.coverage.json next to the tapes")
        mut = None
        if mutation:
            mut = json.loads(mutation.read_text(encoding="utf-8"))["mutation"]
        slug = port or root.name.removeprefix("pgchangeling-").removeprefix("changeling-")
        try:
            doc = mf.write(root / file, port=slug, tapes=entries, coverage=covs or None,
                           mutation=mut)
        except ValueError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(2) from exc
        for t in doc["tapes"]:
            matched = f", {t['matched']:,} matched" if "matched" in t else ""
            typer.echo(f"{t['file']} ({t['role']}): {t['calls']:,} calls{matched}")
        typer.echo(f"wrote {root / file}")

    @manifest_app.command("check")
    def manifest_check(
        command: list[str] = typer.Argument(None, help="Replay program, after --, to check "
                                                       "the matched counts too"),
        root: Path = typer.Option(Path("."), help="The port's tree"),
        file: Path = typer.Option(Path("shadow/verification.json"),
                                  help="The manifest, relative to --root"),
        report: list[str] = typer.Option([], help="tape=report.json from `replay --out`"),
        timeout: float = typer.Option(30.0, help="Seconds to wait for each answer"),
    ) -> None:
        """Fail when a tape's hash or counts no longer agree with the manifest."""
        root = root.resolve()
        problems = mf.check(root / file, root, command=command or None,
                            reports={k: Path(v) for k, v in _pairs(report, "--report").items()},
                            timeout_s=timeout)
        for p in problems:
            typer.echo(p)
        if problems:
            raise typer.Exit(1)
        typer.echo(f"{root / file} holds")
