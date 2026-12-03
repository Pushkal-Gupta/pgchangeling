"""Tests for Mirror's server pool, using a tiny http.server fake instead of a real server."""

from __future__ import annotations

import json
import os
import socket
import sys
import textwrap
import time
from pathlib import Path

import httpx
import pytest

from pgchangeling.mirror.serve import (
    PortInUseError,
    ServerPool,
    ServerSpec,
    ServerStartError,
    load_server_specs,
)
from pgchangeling.runner import PrefixRunner

FAKE = textwrap.dedent(
    """
    import json, os, subprocess, sys, time
    from http.server import BaseHTTPRequestHandler, HTTPServer

    port = int(sys.argv[1])
    delay = float(sys.argv[2])
    pidfile = sys.argv[3] if len(sys.argv) > 3 else None
    if pidfile:
        # A grandchild in the same process group that ignores SIGTERM.
        child = subprocess.Popen([sys.executable, "-c",
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(600)"])
        open(pidfile, "w").write(str(child.pid))
    print("fake starting", flush=True)
    time.sleep(delay)

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/health":
                body = b"ok"
            elif self.path == "/env":
                body = json.dumps(dict(os.environ)).encode()
            else:
                self.send_response(404); self.end_headers(); return
            self.send_response(200); self.end_headers(); self.wfile.write(body)
        def log_message(self, *a):
            print("req", self.path, flush=True)

    print("fake ready", flush=True)
    HTTPServer(("127.0.0.1", port), H).serve_forever()
    """
)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _port_free(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.fixture
def fake(tmp_path: Path) -> Path:
    p = tmp_path / "fake_server.py"
    p.write_text(FAKE)
    return p


def _spec(fake: Path, tmp_path: Path, name: str, port: int, **kw: object) -> ServerSpec:
    args = kw.pop("args", ["0.3"])
    assert isinstance(args, list)
    return ServerSpec(
        name=name,
        argv=[sys.executable, str(fake), str(port), *args],
        cwd=tmp_path,
        port=port,
        log_file=tmp_path / f"{name}.log",
        **kw,  # type: ignore[arg-type]
    )


def test_load_server_specs_expands_home_and_applies_defaults(tmp_path: Path) -> None:
    toml = tmp_path / "s.toml"
    toml.write_text(
        textwrap.dedent(
            """
            [[server]]
            name = "a"
            argv = ["~/venv/bin/server", "--port", "9001"]
            cwd = "~/src"
            port = 9001
            log_file = "~/logs/a.log"
            path_prepend = ["~/venv/bin"]
            [server.env]
            APP_X = "~/bin/x"

            [[server]]
            name = "b"
            argv = ["prog"]
            cwd = "rel"
            port = 9002
            health = "/ping"
            startup_timeout = 5
            """
        )
    )
    a, b = load_server_specs(toml)
    home = Path.home()
    assert a.argv[0] == str(home / "venv/bin/server")
    assert a.cwd == home / "src"
    assert a.log_file == home / "logs/a.log"
    assert a.env["APP_X"] == str(home / "bin/x")
    assert a.path_prepend == [str(home / "venv/bin")]
    assert a.health == "/health"
    assert a.startup_timeout == 900
    assert b.health == "/ping"
    assert b.startup_timeout == 5
    assert b.cwd == tmp_path / "rel"  # relative to the spec file
    assert b.log_file is not None and b.log_file.name == "b.log"


def test_load_server_specs_rejects_duplicate_names_and_ports(tmp_path: Path) -> None:
    toml = tmp_path / "s.toml"
    toml.write_text(
        '[[server]]\nname="a"\nargv=["x"]\ncwd="."\nport=1\n'
        '[[server]]\nname="a"\nargv=["x"]\ncwd="."\nport=2\n'
    )
    with pytest.raises(ValueError, match="duplicate"):
        load_server_specs(toml)
    toml.write_text(
        '[[server]]\nname="a"\nargv=["x"]\ncwd="."\nport=1\n'
        '[[server]]\nname="b"\nargv=["x"]\ncwd="."\nport=1\n'
    )
    with pytest.raises(ValueError, match="duplicate"):
        load_server_specs(toml)


def test_pool_starts_serves_and_stops(
    fake: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_should_not_leak")
    monkeypatch.setenv("HF_TOKEN", "hf_should_not_leak")
    p1, p2 = _free_port(), _free_port()
    specs = [
        _spec(fake, tmp_path, "one", p1, env={"APP_X": "1", "HF_TOKEN": "x"}),
        _spec(fake, tmp_path, "two", p2),
    ]
    with ServerPool(specs) as pool:
        urls = pool.base_urls()
        assert urls == {"one": f"http://127.0.0.1:{p1}", "two": f"http://127.0.0.1:{p2}"}
        assert httpx.get(urls["one"] + "/health").status_code == 200
        env = json.loads(httpx.get(urls["one"] + "/env").text)
        assert env["APP_X"] == "1"
        assert "GITHUB_TOKEN" not in env and "HF_TOKEN" not in env
        assert set(pool.startup_seconds) == {"one", "two"}
        assert pool.startup_seconds["one"] >= 0.3
        pids = [p.pid for p in pool.processes.values()]
    assert _port_free(p1) and _port_free(p2)
    assert not any(_alive(pid) for pid in pids)
    assert "fake ready" in (tmp_path / "one.log").read_text()


def test_pool_kills_whole_process_group_with_sigkill_fallback(fake: Path, tmp_path: Path) -> None:
    port = _free_port()
    pidfile = tmp_path / "child.pid"
    spec = _spec(fake, tmp_path, "g", port, args=["0.1", str(pidfile)])
    start = time.monotonic()
    with ServerPool([spec], kill_timeout=1.0):
        child = int(pidfile.read_text())
        assert _alive(child)
    if not os.environ.get("CI"):  # a cold CI runner is far slower to start; the bound is local
        assert time.monotonic() - start < 15
    deadline = time.monotonic() + 3
    while _alive(child) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(child)


def test_pool_timeout_reports_log_tail_and_cleans_up(fake: Path, tmp_path: Path) -> None:
    port = _free_port()
    spec = _spec(fake, tmp_path, "slow", port, health="/never", startup_timeout=1.5)
    with pytest.raises(ServerStartError) as info, ServerPool([spec]):
        pass
    assert "slow" in str(info.value)
    assert "fake starting" in str(info.value)
    assert _port_free(port)


def test_pool_reports_early_exit_with_log(tmp_path: Path) -> None:
    port = _free_port()
    spec = ServerSpec(
        name="boom",
        argv=[sys.executable, "-c", "print('boom: bad binary', flush=True); raise SystemExit(3)"],
        cwd=tmp_path,
        port=port,
        log_file=tmp_path / "boom.log",
        startup_timeout=30,
    )
    start = time.monotonic()
    with pytest.raises(ServerStartError, match="exited with code 3") as info, ServerPool([spec]):
        pass
    assert "boom: bad binary" in str(info.value)
    assert time.monotonic() - start < 10


def test_pool_refuses_port_in_use(fake: Path, tmp_path: Path) -> None:
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = int(busy.getsockname()[1])
        spec = _spec(fake, tmp_path, "x", port)
        with pytest.raises(PortInUseError), ServerPool([spec]):
            pass
    assert not (tmp_path / "x.log").exists()


def test_pool_failure_of_one_stops_the_others(fake: Path, tmp_path: Path) -> None:
    good, bad = _free_port(), _free_port()
    specs = [
        _spec(fake, tmp_path, "good", good),
        _spec(fake, tmp_path, "bad", bad, health="/never", startup_timeout=1.5),
    ]
    with pytest.raises(ServerStartError), ServerPool(specs):
        pass
    assert _port_free(good)


def test_keep_env_passes_named_host_variables_but_never_secrets(
    fake: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MY_SETTING", "on")
    monkeypatch.setenv("MY_API_KEY", "should_not_leak")
    port = _free_port()
    spec = _spec(fake, tmp_path, "k", port, keep_env=["MY_SETTING", "MY_API_KEY"])
    with ServerPool([spec]) as pool:
        env = json.loads(httpx.get(pool.base_urls()["k"] + "/env").text)
    assert env["MY_SETTING"] == "on"
    assert "MY_API_KEY" not in env


def test_pool_starts_each_server_through_the_runner(fake: Path, tmp_path: Path) -> None:
    # `env NAME=VALUE cmd` stands in for an isolating wrapper such as bwrap or docker.
    port = _free_port()
    spec = _spec(fake, tmp_path, "w", port)
    runner = PrefixRunner(["env", "WRAPPED_BY_RUNNER=1"])
    with ServerPool([spec], runner=runner) as pool:
        assert pool.processes["w"].args[0] == "env"  # type: ignore[index]
        env = json.loads(httpx.get(pool.base_urls()["w"] + "/env").text)
    assert env["WRAPPED_BY_RUNNER"] == "1"
    assert _port_free(port)
    assert "runner: wrap:env" in (tmp_path / "w.log").read_text()
