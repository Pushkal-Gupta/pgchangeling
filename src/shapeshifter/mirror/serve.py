"""Start and stop the servers a Mirror run compares.

A `ServerSpec` describes one server process (for example two implementations of the same
HTTP API). `ServerPool` starts every spec through a `Runner` (shapeshifter.runner) with a
scrubbed environment, each in its own process group, waits for its health endpoint, and on
exit terminates every process group it created: SIGTERM, then SIGKILL after a grace period.

The default runner starts a plain subprocess, which is not a sandbox. Pass a `PrefixRunner`
(for example bwrap, firejail or docker) to isolate servers built from code you do not trust.
"""

from __future__ import annotations

import contextlib
import os
import signal
import socket
import subprocess
import tempfile
import time
import tomllib
from collections.abc import Iterable
from pathlib import Path
from types import TracebackType
from typing import IO, Self

import httpx
from pydantic import BaseModel, Field, model_validator

from shapeshifter.runner import PlainRunner, Runner, scrubbed_env

DEFAULT_LOG_DIR = Path(tempfile.gettempdir()) / "shapeshifter" / "mirror-logs"
DEFAULT_KILL_TIMEOUT = 20.0
LOG_TAIL_LINES = 60


class ServerStartError(RuntimeError):
    """A server did not become healthy. The message carries the tail of its log."""


class PortInUseError(ServerStartError):
    """A spec's port was already taken before the pool started anything."""


def _expand(value: str) -> str:
    return os.path.expanduser(value) if value.startswith("~") else value


class ServerSpec(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z0-9_.-]+$")
    argv: list[str] = Field(min_length=1)
    cwd: Path
    env: dict[str, str] = Field(default_factory=dict)
    path_prepend: list[str] = Field(default_factory=list)
    port: int = Field(ge=1, le=65535)
    health: str = "/health"
    startup_timeout: float = Field(default=900.0, gt=0)
    log_file: Path | None = None
    keep_env: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _expand_home(self) -> Self:
        self.argv = [_expand(a) for a in self.argv]
        self.cwd = self.cwd.expanduser()
        self.env = {k: _expand(v) for k, v in self.env.items()}
        self.path_prepend = [_expand(p) for p in self.path_prepend]
        if self.log_file is None:
            self.log_file = DEFAULT_LOG_DIR / f"{self.name}.log"
        self.log_file = self.log_file.expanduser()
        if not self.health.startswith("/"):
            self.health = "/" + self.health
        return self

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def process_env(self) -> dict[str, str]:
        env = scrubbed_env(self.env, self.keep_env)
        if self.path_prepend:
            env["PATH"] = os.pathsep.join([*self.path_prepend, env.get("PATH", os.defpath)])
        return env


def load_server_specs(path: Path | str) -> list[ServerSpec]:
    """Load `[[server]]` tables from a TOML file. Relative paths resolve against the file."""
    path = Path(path).expanduser()
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    base = path.resolve().parent
    specs: list[ServerSpec] = []
    for raw in data.get("server", []):
        spec = ServerSpec.model_validate(raw)
        if not spec.cwd.is_absolute():
            spec.cwd = base / spec.cwd
        if spec.log_file is not None and not spec.log_file.is_absolute():
            spec.log_file = base / spec.log_file
        specs.append(spec)
    _check_unique(specs)
    return specs


def _check_unique(specs: Iterable[ServerSpec]) -> None:
    names: set[str] = set()
    ports: set[int] = set()
    for s in specs:
        if s.name in names:
            raise ValueError(f"duplicate server name {s.name!r}")
        if s.port in ports:
            raise ValueError(f"duplicate server port {s.port}")
        names.add(s.name)
        ports.add(s.port)


def port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        if s.connect_ex((host, port)) == 0:
            return True
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
        except OSError:
            return True
    return False


def log_tail(path: Path, lines: int = LOG_TAIL_LINES) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"<log unavailable: {exc}>"
    return "\n".join(text.splitlines()[-lines:])


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _signal_group(pgid: int, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, sig)


class ServerPool:
    """Context manager owning one subprocess (and its process group) per spec."""

    def __init__(
        self,
        specs: Iterable[ServerSpec],
        *,
        kill_timeout: float = DEFAULT_KILL_TIMEOUT,
        poll_interval: float = 0.5,
        runner: Runner | None = None,
    ) -> None:
        self.specs = list(specs)
        _check_unique(self.specs)
        self.runner: Runner = runner or PlainRunner()
        self.kill_timeout = kill_timeout
        self.poll_interval = poll_interval
        self.processes: dict[str, subprocess.Popen[bytes]] = {}
        self.startup_seconds: dict[str, float] = {}
        self._logs: dict[str, IO[bytes]] = {}

    def base_urls(self) -> dict[str, str]:
        return {s.name: s.base_url for s in self.specs}

    def start(self) -> None:
        busy = [s for s in self.specs if port_in_use(s.port)]
        if busy:
            raise PortInUseError(
                "port already in use: " + ", ".join(f"{s.name}:{s.port}" for s in busy)
            )
        try:
            started: dict[str, float] = {}
            for spec in self.specs:
                started[spec.name] = self._launch(spec)
            self._wait_healthy(started)
        except BaseException:
            self.stop()
            raise

    def _launch(self, spec: ServerSpec) -> float:
        assert spec.log_file is not None
        spec.log_file.parent.mkdir(parents=True, exist_ok=True)
        log = spec.log_file.open("wb")
        self._logs[spec.name] = log
        argv = self.runner.wrap(spec.argv)
        log.write(
            f"# shapeshifter: argv={argv!r} cwd={spec.cwd} runner: {self.runner.name}\n".encode()
        )
        log.flush()
        self.processes[spec.name] = subprocess.Popen(
            argv,
            cwd=spec.cwd,
            env=spec.process_env(),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        return time.monotonic()

    def _wait_healthy(self, started: dict[str, float]) -> None:
        pending = {s.name: s for s in self.specs}
        with httpx.Client(timeout=2.0, trust_env=False) as client:
            while pending:
                for name, spec in list(pending.items()):
                    proc = self.processes[name]
                    code = proc.poll()
                    if code is not None:
                        raise self._failure(spec, f"exited with code {code} before healthy")
                    try:
                        resp = client.get(spec.base_url + spec.health)
                        if resp.status_code == 200:
                            self.startup_seconds[name] = time.monotonic() - started[name]
                            del pending[name]
                            continue
                    except httpx.HTTPError:
                        pass
                    if time.monotonic() - started[name] > spec.startup_timeout:
                        raise self._failure(
                            spec, f"not healthy at {spec.health} after {spec.startup_timeout:.0f}s"
                        )
                if pending:
                    time.sleep(self.poll_interval)

    def _failure(self, spec: ServerSpec, why: str) -> ServerStartError:
        assert spec.log_file is not None
        self._logs[spec.name].flush()
        return ServerStartError(
            f"server {spec.name!r} (port {spec.port}) {why}. Log {spec.log_file}, last "
            f"{LOG_TAIL_LINES} lines:\n{log_tail(spec.log_file)}"
        )

    def stop(self) -> None:
        procs = list(self.processes.items())
        for _, proc in procs:
            _signal_group(proc.pid, signal.SIGTERM)
        deadline = time.monotonic() + self.kill_timeout
        for _, proc in procs:
            while time.monotonic() < deadline:
                proc.poll()
                if proc.returncode is not None and not _group_alive(proc.pid):
                    break
                time.sleep(0.1)
        for _, proc in procs:
            if proc.poll() is None or _group_alive(proc.pid):
                _signal_group(proc.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
        for log in self._logs.values():
            log.close()
        self.processes.clear()
        self._logs.clear()

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.stop()


__all__: list[str] = [
    "PortInUseError",
    "ServerPool",
    "ServerSpec",
    "ServerStartError",
    "load_server_specs",
    "log_tail",
    "port_in_use",
]
