# Security policy

## Reporting a vulnerability

Please do not open a public issue for a security problem. Report it privately through
GitHub: open the repository's **Security** tab and choose **Report a vulnerability**. Include
what you found, how to reproduce it, and what an attacker could do with it.

You should get a first answer within 7 days. Fixes are released as soon as they are ready,
and reporters are credited unless they ask not to be.

## Supported versions

Only the latest release gets security fixes.

## What Shapeshifter does and does not protect against

Shapeshifter runs programs: the port under replay, the original's test suite while
recording, and the servers Mirror starts. By default it starts them as **plain
subprocesses**. Before starting one it scrubs the environment: only an allowlist of host
variables (such as `PATH`, `HOME` and `LANG`) is passed, and a variable whose name looks like
a secret is never passed. That keeps tokens out of a program's environment by accident. It
does **not** stop a program from reading your files, writing to disk, or using the network.

- Run code you do not trust (including code written by an AI agent) inside a container or
  a VM, or pass a `--wrap` prefix such as bubblewrap, firejail or `docker run`. See the
  README section on isolation.
- Recording runs the original's tests inside your Python process, with the recorder's
  wrappers in place. Record only code you would run anyway.
- Mirror sends requests only to `http://127.0.0.1` and `http://localhost`, never to a remote
  host, and ignores proxy settings from the environment.
- Tapes and reports contain the recorded arguments and results. Do not record workloads
  that pass secrets or personal data through the recorded functions, or review the tape
  before sharing it.

In scope for reports: a way for a replayed program or a tape to run code or reach data
beyond what is described above, a secret that leaks through the environment scrubbing, or
Mirror sending a request to a non-local host.
