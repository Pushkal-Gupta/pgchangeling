"""The quality commands, added to a Typer app: `review` (blind review of survivors), `api`
(API coverage), `readme-check`, `release-check` and `ledger`."""

from __future__ import annotations

import json
import random
import sys
from pathlib import Path

import typer

from . import apicover as ac
from . import manifest as mf
from . import readme_check as rc
from . import release as rl
from . import review as rv
from .fresh import load_spec
from .mutate import Plan


def _globs(root: Path, patterns: list[str]) -> list[str]:
    from .verify_cli import _globs as globs

    return globs(root, patterns)


def _tapes(root: Path, tape: list[str]) -> list[Path]:
    from .verify_cli import _tapes as tapes

    return tapes(root, tape)


def _manifest(root: Path, file: Path) -> dict[str, object]:
    path = root / file
    return mf.load(path) if path.is_file() else {}


def register(app: typer.Typer) -> None:
    ledger_app = typer.Typer(no_args_is_help=True,
                             help="The outcome ledger: releases and the defects found after "
                                  "them.")
    app.add_typer(ledger_app, name="ledger")

    @app.command("review")
    def review_cmd(
        command: list[str] = typer.Argument(..., help="The port's replay program, after --"),
        src: list[str] = typer.Option(..., help="The mutated source file or glob, relative to "
                                                "--root (repeatable), as given to mutate"),
        exclude: list[str] = typer.Option([], help="Glob of files left out (repeatable)"),
        root: Path = typer.Option(Path("."), help="The port's tree; copied, never changed"),
        build: str | None = typer.Option(None, help="Shell command that builds the port"),
        test: list[str] = typer.Option([], help="The port's own tests, a shell command run "
                                                "in the mutant's tree (repeatable)"),
        tape: list[str] = typer.Option([], help="Tape or glob the probes start from "
                                                "(repeatable; default shadow/*.jsonl)"),
        file: Path = typer.Option(Path("shadow/verification.json"),
                                  help="The manifest: survivors and their reasons"),
        spec: Path | None = typer.Option(None, help="A TOML file with \\[\\[survivor]] tables "
                                                    "(where, change, class, why); its "
                                                    "survivors are reviewed too"),
        survivor: list[str] = typer.Option([], help="Review only this survivor, "
                                                    "'where=change' (repeatable)"),
        sample: int | None = typer.Option(None, help="Review this many survivors, picked "
                                                     "with --seed"),
        probes: int = typer.Option(300, help="Recorded calls sent in each spelling the "
                                             "replay never uses"),
        generated: int = typer.Option(5000, help="Generated calls: recorded calls with one or "
                                                 "two places changed to probe-library values"),
        functions: Path | None = typer.Option(None, help="A fresh-input spec: each public "
                                                         "function it lists is probed too, "
                                                         "recorded or not"),
        seed: int = typer.Option(0, help="Seed for the probes and --sample"),
        timeout: float = typer.Option(10.0, help="Seconds to wait for each answer"),
        build_timeout: float = typer.Option(600.0, help="Seconds a build may take"),
        test_timeout: float = typer.Option(900.0, help="Seconds the tests may take"),
        jobs: int = typer.Option(1, "-j", "--jobs", help="Survivors to review at once"),
        link: list[str] = typer.Option([], help="Directory to link into each copy"),
        ignore: list[str] = typer.Option([".git"], help="Name never copied (repeatable)"),
        out: Path | None = typer.Option(None, help="Write the joined report as JSON"),
    ) -> None:
        """Review each survivor blind, then compare with the reasons written for it."""
        root = root.resolve()
        files = sorted(set(_globs(root, src)) - set(_globs(root, exclude)))
        doc = _manifest(root, file)
        mut = doc.get("mutation") if isinstance(doc.get("mutation"), dict) else {}
        assert isinstance(mut, dict)
        if survivor:
            todo: list[rv.Ident] = [(s.split("=", 1)[0], s.split("=", 1)[-1], None)
                                    for s in survivor]
        else:
            todo = [rv.ident(s) for s in mut.get("survivors", [])]
            # A spec file may hold the survivors of a newer run than the manifest's.
            for key in rv.claims_from({}, root / spec if spec else None):
                if not any(rv.covers(key, t) for t in todo):
                    todo.append(key)
        if not todo:
            raise typer.BadParameter("no survivors: none in the manifest and no --survivor")
        if sample is not None and sample < len(todo):
            todo = [todo[i] for i in sorted(random.Random(seed).sample(range(len(todo)),
                                                                       sample))]
        plan = Plan(root=root, files=files, build=build, replay=list(command),
                    tapes=_tapes(root, tape), timeout_s=timeout,
                    build_timeout_s=build_timeout, link=list(link), ignore=list(ignore))
        fns = load_spec(functions).functions if functions else []
        rp = rv.ReviewPlan(plan=plan, tests=list(test), probes=probes, generated=generated,
                           functions=fns, seed=seed, test_timeout_s=test_timeout)
        done = [0]

        def progress(v: rv.Verdict) -> None:
            done[0] += 1
            print(f"  {done[0]}/{len(todo)} {v.where} {v.change}: {v.verdict}",
                  file=sys.stderr, flush=True)

        try:
            rep = rv.review(rp, todo, jobs=jobs,
                            progress=progress)
        except RuntimeError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(2) from exc
        joined = rv.join(rep, rv.claims_from(doc, root / spec if spec else None),
                         mut if len(todo) == len(mut.get("survivors", [])) else None)
        s = joined["review"]
        typer.echo(f"{len(todo)} survivor(s) reviewed blind: "
                   + ", ".join(f"{v} {k}" for k, v in sorted(s["counts"].items())))
        typer.echo("  claims: " + ", ".join(f"{v} {k}" for k, v in sorted(s["stands"].items())))
        if s["equivalence_claims"]:
            typer.echo(f"  equivalence claims refuted: {s['equivalence_refuted']} of "
                       f"{s['equivalence_claims']}")
        if s.get("reviewed_score") is not None:
            typer.echo(f"  reviewed score {s['reviewed_score'] * 100:.1f}% "
                       f"({s['reviewed_score_rule']})")
        for r in joined["survivors"]:
            if r["stands"] in ("refuted", "unexplained", "stale"):
                typer.echo(f"  {r['stands']}: {r['where']} {r['change']} claimed "
                           f"{r['claim']}, review says {r['verdict']}: {r['evidence']}")
        if out:
            out.write_text(json.dumps(joined, indent=2, ensure_ascii=False) + "\n",
                           encoding="utf-8")
        bad = any(r["stands"] in ("refuted", "unexplained", "stale")
                  for r in joined["survivors"])
        raise typer.Exit(1 if bad else 0)

    @app.command("api")
    def api_cmd(
        command: list[str] = typer.Argument(None, help="The port's replay program, after --, "
                                                       "to ask about names and for knockouts"),
        root: Path = typer.Option(Path("."), help="The port's tree"),
        python: str = typer.Option(sys.executable, help="The reference Python, with the "
                                                        "original installed",
                                   show_default="the Python running this command"),
        module: list[str] = typer.Option(..., help="An original module to list (repeatable)"),
        path: list[str] = typer.Option([], help="A directory to put on PYTHONPATH"),
        src: list[str] = typer.Option(..., help="The port's library source, globs relative "
                                                "to --root (leave the adapter out)"),
        exclude: list[str] = typer.Option([], help="Glob of files left out (repeatable)"),
        tape: list[str] = typer.Option([], help="Tape or glob (default shadow/*.jsonl)"),
        build: str | None = typer.Option(None, help="Shell command that builds the port, for "
                                                    "the knockouts"),
        knockout: bool = typer.Option(True, help="Knock each taped port function out and "
                                                 "count the answers that still match"),
        per_name: int = typer.Option(2000, help="Calls replayed per knocked-out function"),
        timeout: float = typer.Option(10.0, help="Seconds to wait for each answer"),
        build_timeout: float = typer.Option(600.0, help="Seconds a build may take"),
        link: list[str] = typer.Option([], help="Directory to link into the copy"),
        ignore: list[str] = typer.Option([".git"], help="Name never copied (repeatable)"),
        out: Path | None = typer.Option(None, help="Write the report as JSON"),
    ) -> None:
        """Report which public names of the original the port has, and adapter logic."""
        root = root.resolve()
        files = sorted(set(_globs(root, src)) - set(_globs(root, exclude)))
        try:
            names = ac.original_names(python, module, path=path)
        except RuntimeError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(2) from exc
        api = ac.port_api(root, files)
        tapes = _tapes(root, tape)
        calls = ac.load_calls(root, tapes)
        answered: set[str] = set()
        if command:
            prefixes = sorted({c.fn.split(":", 1)[0] for c in calls if ":" in c.fn})
            answered = ac.adapter_answers(command, root, names, prefixes, timeout)
        rows = ac.coverage(names, api, calls, answered)
        logic = None
        if command and knockout:
            plan = Plan(root=root, files=files, build=build, replay=list(command),
                        tapes=tapes, timeout_s=timeout, build_timeout_s=build_timeout,
                        link=list(link), ignore=list(ignore))
            try:
                logic = ac.adapter_logic(plan, api, rows, calls, per_name=per_name)
            except RuntimeError as exc:
                typer.echo(f"error: {exc}", err=True)
                raise typer.Exit(2) from exc
        rep = ac.report(python=python, modules=module, names=names, api=api, calls=calls,
                        files=files, root=root, answered=answered, logic=logic)
        typer.echo(rep["api"]["line"])
        for kind, c in rep["api"]["counts"].items():
            typer.echo(f"  {kind}: {c['ported']} of {c['names']} ported "
                       f"({c['through_adapter_only']} through the adapter only), "
                       f"{c['called_by_name']} called by name on a tape")
        for r in logic or []:
            if "knockout" in r:
                typer.echo(f"  knockout of {r['name']}: {r['knockout']}")
            elif r.get("flag"):
                typer.echo(f"  adapter logic: {r['name']}: {r['results_without_function']} of "
                           f"{r['matched_before']} matched calls still match with the port's "
                           f"function knocked out; {r.get('adapter_only_results', '?')} with "
                           "the whole library knocked out")
            elif r.get("through") == "bypass":
                typer.echo(f"  {r['name']}: the adapter never calls the port's function of "
                           "that name (it reaches the library another way)")
        if out:
            out.write_text(json.dumps(rep, indent=2, ensure_ascii=False) + "\n",
                           encoding="utf-8")

    @app.command("readme-check")
    def readme_cmd(
        root: Path = typer.Option(Path("."), help="The port's tree"),
        file: Path = typer.Option(Path("shadow/verification.json"), help="The manifest"),
        readme: Path | None = typer.Option(None, help="The README (default README.md)"),
        api: Path | None = typer.Option(None, help="A report from `api --out`"),
        version: str | None = typer.Option(None, help="The package's version (default: read "
                                                      "from its files or tags)"),
        name: list[str] = typer.Option([], help="The port's package name, for its install "
                                                "lines (repeatable)"),
        out: Path | None = typer.Option(None, help="Write the findings as JSON"),
    ) -> None:
        """Fail when a README claim disagrees with the manifest, the tapes or the API."""
        root = root.resolve()
        doc = _manifest(root, file)
        api_doc = json.loads(api.read_text(encoding="utf-8")) if api else None
        found = rc.check(root, doc, readme=readme, api=api_doc, version=version, names=name)
        for f in found:
            where = f"line {f.line}" if f.line else "README"
            typer.echo(f"{where}: [{f.check}] {f.problem}")
        if out:
            out.write_text(json.dumps([f.as_dict() for f in found], indent=2,
                                      ensure_ascii=False) + "\n", encoding="utf-8")
        if found:
            raise typer.Exit(1)
        typer.echo("the README's checked claims hold")

    @app.command("release-check")
    def release_cmd(
        root: Path = typer.Option(Path("."), help="The port's tree"),
        file: Path | None = typer.Option(None, help="The manifest (default "
                                                    "shadow/verification.json)"),
        review: Path | None = typer.Option(None, help="The review report (default "
                                                      "shadow/review.json)"),
        api: Path | None = typer.Option(None, help="The API coverage report (default "
                                                   "shadow/api.json)"),
        spec: Path | None = typer.Option(None, help="A TOML file with \\[\\[survivor]] reasons"),
        fresh_cmd: str | None = typer.Option(None, help="The fresh-input differential stage, "
                                                        "a shell command; exit 0 is a pass"),
        fresh_result: Path | None = typer.Option(None, help="Its result file (default "
                                                            "shadow/fresh.json)"),
        ledger: Path | None = typer.Option(None, help="The ledger (default "
                                                      "shadow/ledger.jsonl)"),
        record: bool = typer.Option(False, "--record", help="Add the verdict to the ledger"),
        out: Path | None = typer.Option(None, help="Write the verdict as JSON"),
    ) -> None:
        """Refuse a release unless every stage passes."""
        root = root.resolve()
        verdict = rl.release_check(root, file=file and root / file, review=review,
                                   api=api, spec=root / spec if spec else None,
                                   fresh_cmd=fresh_cmd, fresh_result=fresh_result)
        for s in verdict["stages"]:
            typer.echo(f"{s['status']:>7}  {s['name']}: {s['detail']}")
        for f in verdict["readme_findings"]:
            where = f"line {f['line']}" if f["line"] else "README"
            typer.echo(f"         README {where}: [{f['check']}] {f['problem']}")
        typer.echo(f"{verdict['port']} {verdict['version']}: "
                   + ("release allowed" if verdict["allowed"] else "release refused"))
        if record:
            rl.record_check(ledger or rl.ledger_path(root), verdict)
        if out:
            out.write_text(json.dumps(verdict, indent=2, ensure_ascii=False) + "\n",
                           encoding="utf-8")
        raise typer.Exit(0 if verdict["allowed"] else 1)

    @ledger_app.command("release")
    def ledger_release(
        version: str = typer.Argument(..., help="The version released"),
        root: Path = typer.Option(Path("."), help="The port's tree"),
        port: str | None = typer.Option(None, help="The port (default: the manifest's)"),
        ledger: Path | None = typer.Option(None, help="The ledger file"),
        ungated: bool = typer.Option(False, "--ungated", help="Record a release made before "
                                                              "the gate existed"),
        note: str = typer.Option("", help="A note"),
    ) -> None:
        """Record a release; refused unless the gate allowed that version (or --ungated)."""
        root = root.resolve()
        name = port or str(_manifest(root, Path("shadow/verification.json")).get("port")
                           or root.name)
        try:
            rl.record_release(ledger or rl.ledger_path(root), name, version,
                              gated=not ungated, note=note)
        except ValueError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(1) from exc
        typer.echo(f"recorded {name} {version}")

    @ledger_app.command("defect")
    def ledger_defect(
        version: str = typer.Argument(..., help="The released version the defect is in"),
        what: str = typer.Argument(..., help="What was found, with a reproducer"),
        root: Path = typer.Option(Path("."), help="The port's tree"),
        port: str | None = typer.Option(None, help="The port (default: the manifest's)"),
        ledger: Path | None = typer.Option(None, help="The ledger file"),
    ) -> None:
        """Record a defect found after a release."""
        root = root.resolve()
        name = port or str(_manifest(root, Path("shadow/verification.json")).get("port")
                           or root.name)
        try:
            rl.record_defect(ledger or rl.ledger_path(root), name, version, what)
        except ValueError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(1) from exc
        typer.echo(f"recorded a defect in {name} {version}")

    @ledger_app.command("show")
    def ledger_show(
        ledgers: list[Path] = typer.Argument(..., help="Ledger files, one per port"),
    ) -> None:
        """Each port's releases and defects, and the pipeline's rate of reliable ports."""
        res = rl.pipeline(ledgers)
        for p in res["ports"]:
            typer.echo(f"{p['port']}: {p['releases']} release(s), {p['gated_releases']} "
                       f"gated, {p['releases_with_defects']} with a defect found after; "
                       f"newest {p['newest']}: "
                       + ("reliable" if p["reliable"] else "not counted reliable"))
        lo, hi = res["wilson95"]
        typer.echo(f"pipeline: {res['reliable']} of {res['of']} ports reliable "
                   f"(Wilson 95%: {lo * 100:.0f}% to {hi * 100:.0f}%)")
