# Contributing to PGchangeling

Thank you for helping. Bug reports, new language adapters, documentation fixes and tests are
all welcome. If you are an AI agent, or you are using one to do the work, read
[AGENTS.md](AGENTS.md) as well.

## Setup

You need Python 3.11 or newer and [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/Pushkal-Gupta/pgchangeling
cd pgchangeling
uv sync
```

## Checks

All three must pass before a pull request is merged. CI runs all three on Python 3.11 and
3.12, on Linux and macOS.

```sh
uv run pytest
uv run ruff check .
uv run mypy
```

## Style

- Write a test first. A change is done when a test that failed before it passes after it.
  Bug fixes need a test that reproduces the bug.
- Keep dependencies minimal. A new runtime dependency needs a reason in the pull request.
- Type hints everywhere; `mypy --strict` runs on `src/`.
- Lines up to 100 characters; ruff decides the rest.
- Plain, clear English in docs, messages and comments. No emoji.
- Claim only what you measured. If a pull request says something is faster or catches more,
  include the command and its output.
- Tests do not touch the network. Use `httpx.MockTransport` for HTTP, and small local
  scripts for adapters (see `tests/test_pgchangeling.py`).

## How the code is laid out

| Path | What it does |
| --- | --- |
| `src/pgchangeling/__init__.py` | `Recorder`, tapes (`save_tape`, `load_tape`), `Adapter`, `replay`, `cluster`, `match_rate` |
| `src/pgchangeling/__main__.py` | `python -m pgchangeling`: record a tape while pytest runs |
| `src/pgchangeling/cli.py` | The `pgchangeling` command |
| `src/pgchangeling/runner.py` | How programs are started: scrubbed environment, `Runner` protocol, `--wrap` |
| `src/pgchangeling/mirror/` | Mirror: cases, running, normalizing, comparing and reporting across HTTP servers |

## Adding a language adapter

The replay talks to the port over a small JSON-lines protocol (see "The adapter protocol" in
the README), so a new language needs no change to PGchangeling itself. What helps users most
is a small, tested adapter template for that language.

1. Create `adapters/<language>/` with:
   - a minimal adapter program that reads one JSON request per line from stdin, dispatches
     on `fn` to a table of functions, and writes one line back: `{"result": ...}`,
     `{"error": "<exception type name as the original names it>"}` or
     `{"unsupported": true}`. Flush after every line.
   - a README with the build command, the command to pass to `pgchangeling replay`, and
     how the language's values map to JSON (integers, floats, `null`, maps).
2. Add a test under `tests/` that builds or runs the adapter only when the toolchain is on
   `PATH` (skip with a clear reason otherwise) and replays a short tape on it. Check one
   match, one value mismatch, one error, and one `unsupported` answer.
3. Note the edge cases you hit. Common ones: integer size and overflow, float formatting,
   Unicode in strings (lone surrogates cannot be in a tape), regex differences, and how
   the language names its errors.

Keep the adapter simple. Anything clever in the adapter is code the replay is not checking.

## Pull requests

- One topic per pull request. Describe what changed and how you checked it.
- Fill in the AI-use section of the pull request template honestly. Using AI is fine; not
  saying so is not.
- No Developer Certificate of Origin sign-off is required. By opening a pull request you
  agree that your contribution is licensed under the Apache License 2.0, as section 5 of
  the license says.

## Releases

The maintainer releases by hand. Bump `version` in `pyproject.toml`, add a section for it
to `CHANGELOG.md`, run `uv lock`, merge, then start the Release workflow
(`.github/workflows/release.yml`) from the Actions tab. It checks and builds the sdist and
wheel, installs the wheel in a fresh environment and runs `pgchangeling --help`, publishes
to PyPI through trusted publishing (no token is stored), and creates the GitHub release
`v<version>` with the built files attached. It never runs on its own.

## Reporting security problems

Do not open a public issue. See [SECURITY.md](SECURITY.md).

## Conduct

This project follows the [Contributor Covenant](CODE_OF_CONDUCT.md).
