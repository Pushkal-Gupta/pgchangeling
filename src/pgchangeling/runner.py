"""How PGchangeling starts the programs it checks: a port under replay, or a server for Mirror.

By default a program runs as a plain subprocess with a scrubbed environment. That is NOT a
sandbox: the program can read your files and reach the network like any other process you
start. Run code you do not trust inside a container or a VM, or plug in an isolating
wrapper here.

A `Runner` turns the program's argv into the argv that is actually started. Two are built
in:

* `PlainRunner` starts the argv unchanged (the default).
* `PrefixRunner` puts a command in front of it, for example
  ``bwrap --ro-bind / / --dev /dev --unshare-net --``,
  ``firejail --quiet --net=none --`` or ``docker run --rm -i -v "$PWD:/w" -w /w image``.
  On the command line this is ``--wrap "<prefix>"``.

Anything with a ``name`` and a ``wrap(argv)`` method is a runner, so a stricter one can be
written in a few lines.
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Mapping, Sequence
from typing import Protocol, runtime_checkable

# Host variables a program may inherit. Everything else is dropped.
ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "TMPDIR", "TEMP", "TMP",
    "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "TZ",
    "SYSTEMROOT", "COMSPEC", "PATHEXT", "WINDIR",
)
# A variable whose name looks like a secret is never passed on, even when asked for.
SENSITIVE = re.compile(
    r"TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|PRIVATE|API_?KEY|ACCESS_?KEY|AUTH|SESSION|COOKIE",
    re.IGNORECASE,
)


def is_sensitive(name: str) -> bool:
    """True when an environment variable's name looks like it holds a secret."""
    return bool(SENSITIVE.search(name))


def scrubbed_env(extra: Mapping[str, str] | None = None,
                 keep: Sequence[str] = ()) -> dict[str, str]:
    """A fresh environment: the allowlisted host variables, the host variables named in
    `keep`, then `extra`. Names that look like secrets are dropped from all three."""
    env: dict[str, str] = {}
    for name in (*ENV_ALLOWLIST, *keep):
        value = os.environ.get(name)
        if value is not None and not is_sensitive(name):
            env[name] = value
    for name, value in (extra or {}).items():
        if not is_sensitive(name):
            env[name] = str(value)
    return env


@runtime_checkable
class Runner(Protocol):
    """Turns a program's argv into the argv that is started."""

    @property
    def name(self) -> str: ...

    def wrap(self, argv: Sequence[str]) -> list[str]: ...


class PlainRunner:
    """Start the program as it is. No isolation beyond the scrubbed environment."""

    name = "plain"

    def wrap(self, argv: Sequence[str]) -> list[str]:
        return list(argv)


class PrefixRunner:
    """Start the program behind a command prefix such as bwrap, firejail or docker."""

    def __init__(self, prefix: Sequence[str] | str) -> None:
        self.prefix = shlex.split(prefix) if isinstance(prefix, str) else list(prefix)
        if not self.prefix:
            raise ValueError("a wrap prefix needs at least one word")

    @property
    def name(self) -> str:
        return f"wrap:{os.path.basename(self.prefix[0])}"

    def wrap(self, argv: Sequence[str]) -> list[str]:
        return [*self.prefix, *argv]


def runner_from(wrap: str | None) -> Runner:
    """`PrefixRunner(wrap)` when a prefix is given, else `PlainRunner()`."""
    return PrefixRunner(wrap) if wrap else PlainRunner()


__all__ = [
    "ENV_ALLOWLIST",
    "PlainRunner",
    "PrefixRunner",
    "Runner",
    "is_sensitive",
    "runner_from",
    "scrubbed_env",
]
