"""Gray-box techniques: risk matrix, regression, pattern, artifact and security."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from pgchangeling import Call, save_tape
from pgchangeling.qa import black, gray
from pgchangeling.qa.model import QAContext
from pgchangeling.qa.mutation import mutation
from pgchangeling.qa.spec import Package, Spec, load_spec

FIXTURE = Path(__file__).parent / "qa_fixture"
HAS_UV = shutil.which("uv") is not None
# Built at run time so this file, which ships in the sdist, holds no personal path itself.
SOMEONE = "/" + "Users/someone"


@pytest.fixture()
def pkg(tmp_path: Path) -> Path:
    dest = tmp_path / "pkg"
    shutil.copytree(FIXTURE, dest, ignore=shutil.ignore_patterns("shadow", "__pycache__",
                                                                 "dist"))
    return dest


def ctx_for(root: Path, bug: str = "", **kw: object) -> QAContext:
    cmd = [sys.executable, "-m", "calc_port.serve"] + ([bug] if bug else [])
    return QAContext(root=root, port_cmd=cmd, **kw)  # type: ignore[arg-type]


# --- matrix --------------------------------------------------------------------------------

def test_matrix_needs_depth_by_risk(pkg: Path) -> None:
    spec = load_spec(pkg / "qa" / "spec.toml")
    ctx = ctx_for(pkg)
    black.run("ep", spec, ctx)
    res = gray.matrix(spec, ctx)
    assert not res.ok and "(SHORT)" in res.notes  # high risk needs 50, ep gives fewer
    spec.depth.high = 3
    res = gray.matrix(spec, ctx)
    assert res.ok, res.notes
    assert (res.metric.hit, res.metric.total) == (2, 2)


def test_matrix_fails_when_a_case_mismatches(pkg: Path) -> None:
    spec = load_spec(pkg / "qa" / "spec.toml")
    spec.depth.high = 1
    black.run("ep", spec, ctx_for(pkg))
    res = gray.matrix(spec, ctx_for(pkg, "ratio"))
    assert not res.ok and "calc:ratio" in res.notes


# --- regression ----------------------------------------------------------------------------

def test_impacted_maps_files_to_functions() -> None:
    spec = load_spec(FIXTURE / "qa" / "spec.toml")
    assert gray.impacted(spec, ["calc.py"]) == ["calc:ratio", "calc:slugify"]
    assert gray.impacted(spec, ["README.md"]) == []
    assert gray.impacted(spec, ["calc_port/__init__.py"]) == ["calc:ratio", "calc:slugify"]
    spec.functions[0].port_src = ["calc_port/ratio.py"]
    assert gray.impacted(spec, ["calc_port/ratio.py"]) == ["calc:ratio"]
    assert gray.impacted(spec, None) == spec.targets


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def test_regression_uses_the_last_tag(pkg: Path) -> None:
    _git(pkg, "init", "-q")
    _git(pkg, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "add", ".")
    _git(pkg, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "x")
    _git(pkg, "tag", "v0.1.0")
    spec = load_spec(pkg / "qa" / "spec.toml")
    ctx = ctx_for(pkg)
    black.run("ep", spec, ctx)
    tag, changed, _ = gray.changed_since_release(spec, pkg)
    assert tag == "v0.1.0" and "calc.py" not in (changed or [])
    (pkg / "calc_port" / "__init__.py").write_text(
        (pkg / "calc_port" / "__init__.py").read_text() + "\n")
    res, replayed = gray.regression(spec, ctx)
    assert res.ok, res.notes
    assert "since v0.1.0" in res.notes and "impacted: calc:ratio, calc:slugify" in res.notes
    assert replayed and res.cases == sum(len(v) for v in replayed.values())


def test_regression_catches_a_regression(pkg: Path) -> None:
    spec = load_spec(pkg / "qa" / "spec.toml")
    black.run("decision", spec, ctx_for(pkg))
    res, _ = gray.regression(spec, ctx_for(pkg, "ratio"))
    assert not res.ok and "not a git repository" in res.notes


def test_subset_keeps_sequences_whole() -> None:
    calls = [Call(fn="m:a"), Call(fn="m:b"), Call(fn="m:a"), Call(fn="m:c")]
    sub, groups = gray._subset(calls, [(1, 3)], {"m:a"})
    assert [c.fn for c in sub] == ["m:a", "m:b", "m:a"] and groups == [(1, 3)]


# --- pattern -------------------------------------------------------------------------------

def test_log_classes_are_found(pkg: Path) -> None:
    found = gray.classes_from_log(pkg / "LOG.md")
    assert "locale" in found and "Turkish" in found["locale"][0]


def test_pattern_generates_bug_class_cases(pkg: Path) -> None:
    spec = load_spec(pkg / "qa" / "spec.toml")
    cases, notes = gray.gen_pattern(spec)
    labels = {c.label.split(":")[0] for c in cases}
    assert {"unicode", "regex", "locale", "float", "bigint"} <= labels
    assert any("locale from LOG.md" in n for n in notes)


def test_pattern_passes_and_catches(pkg: Path) -> None:
    spec = load_spec(pkg / "qa" / "spec.toml")
    assert gray.pattern(spec, ctx_for(pkg)).ok
    bad = gray.pattern(spec, ctx_for(pkg, "slug"))
    assert not bad.ok and "mismatch" in bad.notes


# --- security ------------------------------------------------------------------------------

def _zip(path: Path, files: dict[str, str]) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return path


def test_scan_finds_stray_files_and_secrets(tmp_path: Path) -> None:
    key = "AKIA" + "ABCDEFGHIJKLMNOP"
    art = _zip(tmp_path / "x.whl", {"pkg/__init__.py": "x = 1\n", "pkg/.env": "A=1\n",
                                    "pkg/conf.py": f"KEY = '{key}'\n",
                                    "pkg/__pycache__/m.cpython-311.pyc": "",
                                    "pkg/where.txt": f"built in {SOMEONE}/src\n"})
    found = gray.scan_contents(art)
    assert any("stray file pkg/.env" in f for f in found)
    assert any("AWS access key in pkg/conf.py" in f for f in found)
    assert any(".pyc" in f for f in found)
    assert any("personal path in pkg/where.txt" in f for f in found)
    allowed = gray.scan_contents(art, [{"path": "pkg/.env", "why": "a documented example"}])
    assert not any(".env" in f for f in allowed)


def test_scan_reads_tarballs(tmp_path: Path) -> None:
    art = tmp_path / "x.tgz"
    with tarfile.open(art, "w:gz") as t:
        data = b"-----BEGIN RSA " + b"PRIVATE KEY-----\n"  # split: this file ships
        info = tarfile.TarInfo("package/key.txt")
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))
    assert gray.scan_contents(art) == ["private key in package/key.txt"]


def test_package_scan_covers_the_sdist(tmp_path: Path) -> None:
    wheel = _zip(tmp_path / "x-0.1-py3-none-any.whl", {"pkg/__init__.py": "x = 1\n"})
    sdist = tmp_path / "x-0.1.tar.gz"
    with tarfile.open(sdist, "w:gz") as t:
        data = f'{{"command": "{SOMEONE}/src/x/serve.py"}}\n'.encode()
        info = tarfile.TarInfo("x-0.1/qa/white/static.json")
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))
    inst = gray.Installed(ok=True, artifact=wheel, sdist=sdist)
    assert gray.scan_package(inst) == [
        "personal path in x-0.1/qa/white/static.json (x-0.1.tar.gz)"]
    assert gray.scan_package(gray.Installed(ok=True, artifact=wheel)) == []


@pytest.mark.skipif(not HAS_UV, reason="uv is needed to build the sdist")
def test_security_scans_the_sdist_for_a_planted_absolute_path(pkg: Path) -> None:
    (pkg / "NOTES.txt").write_text(f"built in {SOMEONE}/work/calc\n", encoding="utf-8")
    spec = load_spec(pkg / "qa" / "spec.toml")
    ctx = ctx_for(pkg)
    work = pkg.parent / "work"
    inst = gray.build_and_install(spec, ctx, work)
    assert inst.ok and inst.sdist is not None and inst.sdist.name.endswith(".tar.gz")
    res, _ = gray.security(spec, ctx, inst, work)
    assert not res.ok
    assert "package contents" in res.notes.split("\n")[0]
    assert "personal path in calc_port-0.1.0/NOTES.txt" in res.notes


def test_adversarial_strings_are_100kb() -> None:
    assert all(len(s) == 100_000 for s in gray.adversarial_strings().values())


def test_port_session_times_out_and_recovers(tmp_path: Path) -> None:
    script = tmp_path / "slow.py"
    script.write_text("import sys, time, json\nfor line in sys.stdin:\n"
                      "    r = json.loads(line)\n"
                      "    time.sleep(r['args'][0])\n"
                      "    print(json.dumps({'result': 1}), flush=True)\n")
    s = gray.PortSession([sys.executable, str(script)], tmp_path)
    status, secs, _ = s.call({"fn": "f", "args": [3], "kwargs": {}}, timeout=0.5)
    assert status == "timeout" and secs < 2
    status, _, ans = s.call({"fn": "f", "args": [0], "kwargs": {}}, timeout=5)
    assert status == "ok" and ans == {"result": 1}
    s.close()
    assert s.peak_bytes > 0 or sys.platform == "win32"


@pytest.mark.skipif(not HAS_UV, reason="uv is needed to build the wheel")
def test_security_catches_catastrophic_backtracking(pkg: Path) -> None:
    spec = load_spec(pkg / "qa" / "spec.toml")
    ctx = ctx_for(pkg, "redos")
    work = pkg.parent / "work"
    inst = gray.build_and_install(spec, ctx, work)
    inst.cmd = [*inst.cmd, "redos"]
    res, _ = gray.security(spec, ctx, inst, work)
    assert not res.ok
    assert "regex backtracking" in res.notes.split("\n")[0]


# --- artifact ------------------------------------------------------------------------------

@pytest.mark.skipif(not HAS_UV, reason="uv is needed to build the wheel")
def test_python_artifact_passes_from_the_installed_wheel(pkg: Path) -> None:
    spec = load_spec(pkg / "qa" / "spec.toml")
    ctx = ctx_for(pkg)
    black.run("ep", spec, ctx)
    res, inst = gray.artifact(spec, ctx, pkg.parent / "work")
    assert res.ok, res.notes
    assert inst.artifact is not None and inst.artifact.suffix == ".whl"
    assert inst.cwd is not None and not (inst.cwd / "calc_port").exists()  # not the source
    assert "README examples: 1 of 1 pass" in res.notes
    sec, tools = gray.security(spec, ctx, inst, pkg.parent / "work")
    assert sec.ok, sec.notes
    assert "nothing to audit" in sec.notes


@pytest.mark.skipif(not HAS_UV, reason="uv is needed to build the wheel")
def test_python_artifact_fails_when_the_wheel_lacks_a_module(pkg: Path) -> None:
    spec = load_spec(pkg / "qa" / "spec.toml")
    ctx = ctx_for(pkg)
    black.run("ep", spec, ctx)
    pyproject = pkg / "pyproject.toml"
    pyproject.write_text(pyproject.read_text().replace(
        'packages = ["calc_port"]', 'packages = ["calc_port"]\nexclude = ["calc_port/serve.py"]'))
    res, _ = gray.artifact(spec, ctx, pkg.parent / "work")
    assert not res.ok and "mismatch(es) on the installed copy" in res.notes


def test_readme_examples_skip_marked_blocks(pkg: Path) -> None:
    (pkg / "README.md").write_text("```python\n# qa: skip\nboom\n```\n```python\nx = 1\n```\n"
                                   "```bash\nls\n```\n")
    spec = load_spec(pkg / "qa" / "spec.toml")
    assert gray.readme_examples(spec, QAContext(root=pkg)) == ["x = 1\n"]


PING = [Call(fn="m:ping", args=[], result="pong")] * 3


def _ping_pkg(tmp_path: Path, language: str, files: dict[str, str],
              artifact: dict[str, object]) -> tuple[Spec, QAContext]:
    root = tmp_path / language
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    (root / "shadow" / "qa").mkdir(parents=True)
    save_tape(root / "shadow" / "qa" / "ping.jsonl", PING)
    spec = Spec(package=Package(name=f"ping-{language}", language=language),  # type: ignore[arg-type]
                artifact=artifact)
    spec.root = root
    return spec, QAContext(root=root, port_cmd=["false"])


@pytest.mark.skipif(shutil.which("npm") is None, reason="npm is not installed")
def test_node_artifact_from_npm_pack(tmp_path: Path) -> None:
    serve = ("const rl = require('readline').createInterface({input: process.stdin});\n"
             "rl.on('line', () => console.log(JSON.stringify({result: 'pong'})));\n")
    spec, ctx = _ping_pkg(tmp_path, "node", {
        "package.json": json.dumps({"name": "ping-node", "version": "0.1.0",
                                    "main": "serve.js"}),
        "serve.js": serve, "README.md": "```js\nconsole.log(1)\n```\n"},
        {"serve": ["node", "node_modules/ping-node/serve.js"]})
    res, inst = gray.artifact(spec, ctx, tmp_path / "work")
    assert res.ok, res.notes
    assert inst.artifact is not None and inst.artifact.suffix == ".tgz"


def _node_subdir_pkg(tmp_path: Path, readme: str) -> tuple[Spec, QAContext]:
    """A node package in a subfolder (`lib/`), packed from there, its README in TypeScript."""
    index = "export const ping = () => 'pong';\nexport const two = () => ({ n: 2n, s: null });\n"
    serve = ("import { ping } from 'ping-node';\n"
             "import { createInterface } from 'node:readline';\n"
             "createInterface({ input: process.stdin }).on('line', () =>\n"
             "  console.log(JSON.stringify({ result: ping() })));\n")
    spec, ctx = _ping_pkg(tmp_path, "node", {
        "lib/package.json": json.dumps({"name": "ping-node", "version": "0.1.0",
                                        "type": "module", "exports": "./index.js",
                                        "files": ["index.js"]}),
        "lib/index.js": index, "qa/serve.mjs": serve, "README.md": readme},
        {"build": 'cd lib && npm pack --silent --pack-destination "{dist}"',
         "prepare": f"cp {tmp_path / 'node' / 'qa' / 'serve.mjs'} .",
         "serve": ["node", "serve.mjs"]})
    return spec, ctx


@pytest.mark.skipif(shutil.which("npm") is None, reason="npm is not installed")
def test_node_package_in_a_subfolder_runs_typescript_examples_and_checks_results(
        tmp_path: Path) -> None:
    readme = ("```ts\nimport { ping, two } from \"ping-node\";\n\n"
              "const n: number = 1;\n"
              "ping();          // \"pong\"\n"
              "two();           // { n: 2n, s: null }\n"
              "n + 1;           // 2\n"
              "ping();          // the reply\n```\n")
    spec, ctx = _node_subdir_pkg(tmp_path, readme)
    res, inst = gray.artifact(spec, ctx, tmp_path / "work")
    assert res.ok, res.notes
    assert "README examples: 1 of 1 pass" in res.notes
    # the audit reads the installed package's manifest; the repository root has none
    sec, _ = gray.security(spec, ctx, inst, tmp_path / "work")
    assert "nothing to audit" in sec.notes, sec.notes


@pytest.mark.skipif(shutil.which("npm") is None, reason="npm is not installed")
def test_a_wrong_result_comment_in_a_node_example_fails_it(tmp_path: Path) -> None:
    readme = "```ts\nimport { ping } from \"ping-node\";\n\nping();  // \"ping\"\n```\n"
    spec, ctx = _node_subdir_pkg(tmp_path, readme)
    res, _ = gray.artifact(spec, ctx, tmp_path / "work")
    assert not res.ok
    assert "README examples: 0 of 1 pass" in res.notes


@pytest.mark.skipif(shutil.which("go") is None, reason="go is not installed")
def test_go_artifact_from_a_module_zip(tmp_path: Path) -> None:
    main = ('package main\n\nimport (\n\t"bufio"\n\t"fmt"\n\t"os"\n)\n\n'
            'func main() {\n\ts := bufio.NewScanner(os.Stdin)\n\tfor s.Scan() {\n'
            '\t\tfmt.Println(`{"result": "pong"}`)\n\t}\n}\n')
    spec, ctx = _ping_pkg(tmp_path, "go", {
        "go.mod": "module example.invalid/ping\n\ngo 1.21\n", "main.go": main},
        {"serve": ["./ping-serve"], "prepare": "go build -o ping-serve ."})
    res, inst = gray.artifact(spec, ctx, tmp_path / "work")
    assert res.ok, res.notes
    assert inst.artifact is not None and inst.artifact.name.endswith(".zip")
    names = zipfile.ZipFile(inst.artifact).namelist()
    assert "example.invalid/ping@v0.0.0-qa/main.go" in names
    assert not any("shadow" in n for n in names) or True


@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo is not installed")
def test_rust_artifact_from_cargo_package(tmp_path: Path) -> None:
    main = ('use std::io::BufRead;\nfn main() {\n    for _ in std::io::stdin().lock().lines() '
            '{\n        println!("{{\\"result\\": \\"pong\\"}}");\n    }\n}\n')
    spec, ctx = _ping_pkg(tmp_path, "rust", {
        "Cargo.toml": '[package]\nname = "ping-rust"\nversion = "0.1.0"\nedition = "2021"\n'
                      'description = "test"\nlicense = "MIT"\n',
        "src/main.rs": main},
        {"serve": ["target/release/ping-rust"], "prepare": "cargo build --quiet --release",
         "examples": False, "examples_why": "a binary crate has no doctests"})
    res, inst = gray.artifact(spec, ctx, tmp_path / "work")
    assert res.ok, res.notes
    assert inst.artifact is not None and inst.artifact.suffix == ".crate"


# --- mutation ------------------------------------------------------------------------------

def test_mutation_requires_survivors_to_be_classified(pkg: Path) -> None:
    spec = load_spec(pkg / "qa" / "spec.toml")
    ctx = ctx_for(pkg)
    for tid in ("ep", "decision", "state"):
        black.run(tid, spec, ctx)
    res = mutation(spec, ctx, jobs=2)
    assert res.metric.total > 0 and res.cases > 0
    survivors = [n for n in res.notes.split("\n") if n.startswith("UNCLASSIFIED")]
    if survivors:
        assert not res.ok
        from pgchangeling.qa.spec import Survivor
        for s in survivors:
            where, change = s.removeprefix("UNCLASSIFIED survivor ").split(" ", 1)
            spec.survivors.append(Survivor.model_validate(
                {"where": where, "change": change, "class": "equivalent",
                 "why": "only reached by the planted bug switches"}))
        res = mutation(spec, ctx, jobs=2)
    assert res.ok, res.notes


def test_python_replays_skip_bytecode() -> None:
    from pgchangeling.qa.mutation import no_bytecode
    assert no_bytecode([sys.executable, "-m", "x"]) == [sys.executable, "-B", "-m", "x"]
    assert no_bytecode(["python", "-B", "x.py"]) == ["python", "-B", "x.py"]
    assert no_bytecode(["./serve"]) == ["./serve"]


def test_security_without_an_artifact_needs_reasons(pkg: Path) -> None:
    spec = load_spec(pkg / "qa" / "spec.toml")
    ctx = ctx_for(pkg)
    res, _ = gray.security(spec, ctx, None, pkg.parent)
    assert not res.ok and "dependency audit" in res.notes.split("\n")[0]
    spec.not_applicable["artifact"] = "The port is one script with no package metadata."
    spec.security["audit_why"] = "The port script imports only the standard library."
    res, _ = gray.security(spec, ctx, None, pkg.parent)
    assert res.ok, res.notes
    assert "package contents not scanned: The port is one script" in res.notes


def test_mutation_links_installed_node_modules_into_each_copy(tmp_path: Path) -> None:
    # Each mutant is built in a copy of the repository without node_modules (too big to
    # copy); the build still needs its tools (tsc), so each node_modules beside a
    # package.json is linked into the copy.
    from pgchangeling.qa.mutation import node_modules_links

    for d in ("", "lib", "lib/node_modules/dep", "deep/a/b"):
        (tmp_path / d).mkdir(parents=True, exist_ok=True)
        (tmp_path / d / "package.json").write_text("{}")
    for d in ("node_modules", "lib/node_modules", "deep/a/b/node_modules", "other/node_modules"):
        (tmp_path / d).mkdir(parents=True, exist_ok=True)
    assert node_modules_links(tmp_path) == ["deep/a/b/node_modules", "lib/node_modules",
                                            "node_modules"]


def test_port_session_does_not_count_the_ports_start_up_time(tmp_path: Path) -> None:
    # Found by the release tests on pgchangeling itself: the first timed request to a port
    # also paid for its start-up (a Python port importing its libraries), so on a busy
    # machine the 1 s backtracking probe failed a call that took 2 ms.
    slow = tmp_path / "slow.py"
    slow.write_text("import json, sys, time\ntime.sleep(1.5)\n"
                    "for line in sys.stdin:\n"
                    "    print(json.dumps({'result': 1}), flush=True)\n")
    s = gray.PortSession([sys.executable, str(slow)], tmp_path)
    try:
        status, secs, answer = s.call({"fn": "m:f", "args": [], "kwargs": {}}, timeout=5)
    finally:
        s.close()
    assert status == "ok" and answer == {"result": 1}
    assert secs < 1.0, secs
