"""The verification commands, `mutate` and `manifest write|check`, added to a Typer app."""

from __future__ import annotations

import glob
import json
import sys
from pathlib import Path

import typer

from . import branches as br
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


def _coverage_reports(root: Path, doc: dict[str, object], given: list[str]) -> list[Path]:
    """The per-tape coverage reports the manifest's figure was merged from: --report globs,
    else one per `by_tape` key (a tape file, or a role naming the manifest's tapes)."""
    if given:
        return [root / p for p in _globs(root, given)]
    cov = doc.get("coverage")
    keys = list(cov.get("by_tape", {})) if isinstance(cov, dict) else []
    raw = doc.get("tapes")
    tapes = [t for t in raw if isinstance(t, dict)] if isinstance(raw, list) else []
    out: list[Path] = []
    for k in keys:
        if "/" in k:
            hits = [coverage_path(root / k)]
        else:
            hits = [coverage_path(root / t["file"]) for t in tapes if t.get("role") == k]
            hits = [h for h in hits if h.exists()] or [root / "shadow" / f"{k}.coverage.json"]
        for h in hits:
            if not h.exists():
                raise typer.BadParameter(f"no coverage report for {k} (looked for {h})")
            if h not in out:
                out.append(h)
    if not out:
        raise typer.BadParameter("no coverage reports: the manifest's coverage has no "
                                 "by_tape; name them with --report")
    return out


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

    @app.command("branches")
    def branches_cmd(
        root: Path = typer.Option(Path("."), help="The port's tree"),
        file: Path = typer.Option(Path("shadow/verification.json"),
                                  help="The manifest, relative to --root"),
        original: list[Path] = typer.Option([], help="Where the original's source is, as "
                                                     "it was recorded (repeatable); needed "
                                                     "for reports without function regions"),
        report: list[str] = typer.Option([], help="Coverage report or glob, relative to "
                                                  "--root (default: the manifest's by_tape)"),
        api: Path | None = typer.Option(None, help="The API coverage report (default "
                                                   "shadow/api.json when present)"),
        write: bool = typer.Option(False, "--write", help="Write the split into the "
                                                          "manifest, keeping verdicts"),
    ) -> None:
        """Split branch coverage into the measured modules and ported code, and name each
        missed branch in ported code with its verdict."""
        root = root.resolve()
        path = root / file
        doc = mf.load(path)
        cov = doc.get("coverage")
        if not isinstance(cov, dict) or "branches" not in cov:
            raise typer.BadParameter(f"{path}: no branch coverage")
        reps = [json.loads(p.read_text(encoding="utf-8"))
                for p in _coverage_reports(root, doc, report)]
        scope = list(cov.get("scope") or [])
        missing: dict[str, set[tuple[int, int]]] = {}
        totals: dict[str, int] = {}
        for rep in reps:
            for name, f in rep.get("files", {}).items():
                if not br.in_scope(name, scope):
                    continue
                arcs = {(int(a), int(b)) for a, b in f["missing_branches"]}
                totals.setdefault(name, int(f["branches"][1]))
                missing[name] = missing[name] & arcs if name in missing else arcs
        whole = [sum(totals.values()) - sum(map(len, missing.values())), sum(totals.values())]
        if whole != list(cov["branches"]):
            typer.echo(f"error: the reports give {whole[0]} of {whole[1]} branches; the "
                       f"manifest says {cov['branches'][0]} of {cov['branches'][1]}", err=True)
            raise typer.Exit(2)
        try:
            regs = br.regions_from_reports(reps)
            if regs is None:
                if not original:
                    raise typer.BadParameter("the reports have no function regions; give "
                                             "--original")
                regs = br.regions(original, sorted(totals))
            declared = [{k: v for k, v in e.items() if k != "branches"}
                        for e in cov.get("not_ported", [])]
            got = br.split(missing, totals, regs, declared)
        except (ValueError, RuntimeError) as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(2) from exc
        got["ported"]["missed"] = br.keep_verdicts(
            got["ported"]["missed"], (cov.get("ported") or {}).get("missed", []))
        new = {**cov, "ported": got["ported"]}
        if declared:
            new["not_ported"] = got["not_ported"]
        api_path = api or root / "shadow" / "api.json"
        api_doc = (json.loads(api_path.read_text(encoding="utf-8"))
                   if api_path.is_file() else None)
        typer.echo(br.line(new))
        for e in new.get("not_ported", []):
            typer.echo(f"  not ported: {e['name']} ({e['branches'][0]} of "
                       f"{e['branches'][1]} branches run): {e['why']}")
        for m in new["ported"]["missed"]:
            verdict = (f"{m['verdict']}: {m.get('why', '')}" if "verdict" in m
                       else "no verdict")
            typer.echo(f"  missed in ported code: {m['where']} ({m['function']}): {verdict}")
        problems = [f"declared not ported, but no measured file or function has that name: "
                    f"{u}" for u in got["unknown"]] + br.problems(new, api_doc)
        for p in problems:
            typer.echo(f"problem: {p}")
        if write:
            doc["coverage"] = new
            errors = mf.validate(doc)
            if errors:
                typer.echo("error: " + "; ".join(errors), err=True)
                raise typer.Exit(2)
            mf.dump(path, doc)
            typer.echo(f"wrote {path}")
        if problems:
            raise typer.Exit(1)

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
