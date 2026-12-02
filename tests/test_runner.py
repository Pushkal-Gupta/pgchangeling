"""The runner seam: a scrubbed environment by default, and a prefix to plug in isolation."""

from __future__ import annotations

import sys
import textwrap
from pathlib import Path

import pytest

from shapeshifter import Adapter, Call, replay
from shapeshifter.runner import (
    PlainRunner,
    PrefixRunner,
    Runner,
    is_sensitive,
    runner_from,
    scrubbed_env,
)


def test_scrubbed_env_keeps_the_allowlist_and_drops_the_rest(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("SOME_RANDOM_THING", "x")
    monkeypatch.setenv("GITHUB_TOKEN", "should_not_leak")
    env = scrubbed_env()
    assert env["PATH"] == "/usr/bin"
    assert "SOME_RANDOM_THING" not in env and "GITHUB_TOKEN" not in env


def test_scrubbed_env_never_passes_a_secret_even_when_asked(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "nope")
    monkeypatch.setenv("FEATURE_FLAG", "1")
    env = scrubbed_env({"OPENAI_API_KEY": "nope", "MODE": "fast"},
                       keep=["AWS_SECRET_ACCESS_KEY", "FEATURE_FLAG"])
    assert env["FEATURE_FLAG"] == "1" and env["MODE"] == "fast"
    assert "AWS_SECRET_ACCESS_KEY" not in env and "OPENAI_API_KEY" not in env


@pytest.mark.parametrize("name", ["HF_TOKEN", "db_password", "MY_API_KEY", "AUTH_HEADER",
                                  "SESSION_ID", "CLIENT_SECRET", "AWS_ACCESS_KEY_ID"])
def test_secret_looking_names(name: str) -> None:
    assert is_sensitive(name)


@pytest.mark.parametrize("name", ["PATH", "HOME", "LANG", "MODE"])
def test_plain_names(name: str) -> None:
    assert not is_sensitive(name)


def test_runners() -> None:
    assert PlainRunner().wrap(["a", "b"]) == ["a", "b"]
    r = PrefixRunner("bwrap --ro-bind / / --unshare-net --")
    assert r.wrap(["a"]) == ["bwrap", "--ro-bind", "/", "/", "--unshare-net", "--", "a"]
    assert r.name == "wrap:bwrap"
    assert isinstance(runner_from(None), PlainRunner)
    assert isinstance(runner_from("firejail --"), PrefixRunner)
    assert isinstance(PlainRunner(), Runner) and isinstance(r, Runner)
    with pytest.raises(ValueError):
        PrefixRunner("")


ECHO_ENV = textwrap.dedent('''
    import json, os, sys
    for line in sys.stdin:
        sys.stdout.write(json.dumps({"result": dict(os.environ)}) + "\\n"); sys.stdout.flush()
''')


def _env_seen(tmp_path: Path, adapter_kw: dict[str, object]) -> dict[str, str]:
    impl = tmp_path / "echo_env.py"
    impl.write_text(ECHO_ENV)
    adapter = Adapter([sys.executable, str(impl)], **adapter_kw)  # type: ignore[arg-type]
    [res] = replay([Call(fn="m:f", result={})], adapter)
    assert isinstance(res.got, dict)
    return res.got


def test_adapter_runs_the_port_with_a_scrubbed_environment(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "should_not_leak")
    monkeypatch.setenv("KEEP_ME", "yes")
    env = _env_seen(tmp_path, {"keep_env": ["KEEP_ME"], "env": {"EXTRA": "1"}})
    assert "GITHUB_TOKEN" not in env
    assert env["KEEP_ME"] == "yes" and env["EXTRA"] == "1"


def test_adapter_starts_the_port_through_the_runner(tmp_path: Path) -> None:
    env = _env_seen(tmp_path, {"runner": PrefixRunner(["env", "WRAPPED_BY_RUNNER=1"])})
    assert env["WRAPPED_BY_RUNNER"] == "1"


def test_cli_replay_accepts_a_wrap_prefix(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from shapeshifter import save_tape
    from shapeshifter.cli import app

    impl = tmp_path / "check.py"
    impl.write_text(textwrap.dedent('''
        import json, os, sys
        for line in sys.stdin:
            ok = os.environ.get("WRAPPED_BY_RUNNER") == "1"
            sys.stdout.write(json.dumps({"result": ok}) + "\\n"); sys.stdout.flush()
    '''))
    tape = tmp_path / "t.jsonl"
    save_tape(tape, [Call(fn="m:f", result=True)])
    res = CliRunner().invoke(app, ["replay", str(tape), "--wrap", "env WRAPPED_BY_RUNNER=1",
                                   "--", sys.executable, str(impl)])
    assert res.exit_code == 0, res.output
    assert "1 of 1 calls match" in res.output
