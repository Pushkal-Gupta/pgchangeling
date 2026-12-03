# PGchangeling

PGchangeling checks that a port of a library to another language behaves like the original.
It records real calls to the original, replays them on the port, groups the mismatches, and
reports a match rate.

A port's test suite is not enough proof. A suite covers the paths someone thought to test.
The calls that real work makes cover the paths that actually happen. So PGchangeling checks
the port against the original's recorded behaviour:

1. **Record.** Run the original's tests (or any workload) with chosen functions wrapped.
   Each call's arguments and its result or exception type are saved to a tape, one JSON
   line per call. A call whose values do not survive a JSON round trip is skipped and
   counted, never guessed.
2. **Replay.** Send each recorded call to the port as one JSON line on stdin and read one
   JSON line back. The port can be written in any language.
3. **Cluster.** Floats compare within a tolerance. Mismatches are grouped by function and
   kind (wrong value, wrong exception, not implemented, crash), biggest group first. Each
   group is one piece of work, with its failing calls as the test.
4. **Measure.** The match rate is the share of recorded calls the port answers the same
   way. Track it while the port is built.

It also includes **Mirror** (`pgchangeling.mirror`), the same idea for services: send the
same HTTP requests to two or more local servers that implement one API, normalize away noise
such as ids and timestamps, and report every difference with a correctness flag.

PGchangeling was built for and is used by [pgremlin](https://pgremlin.com). This repository
holds only the verification tool. The agent that writes ports is not part of it.

## Install

Python 3.11 or newer. The package is published on PyPI as `pgchangeling`:

```sh
pip install pgchangeling
```

or, to get the `pgchangeling` command on its own without touching a project's environment:

```sh
uv tool install pgchangeling
```

Then the commands below work as written: `pgchangeling --help`, `pgchangeling replay ...`
and `python -m pgchangeling ...`. Two extras add optional parts. `record` installs pytest,
which `pgchangeling record` uses to run the original's tests, and `coverage` installs
coverage.py for `--coverage`:

```sh
pip install "pgchangeling[record,coverage]"
```

For development, see [CONTRIBUTING.md](CONTRIBUTING.md).

## Quickstart

The `examples/quickstart` folder has a small Python library (`slugs.py`), its tests, and a
stand-in port (`port.py`) with two bugs put in on purpose.

Record a tape while the original's tests run. Use the Python in which the original is
importable, with PGchangeling and pytest installed in it:

```sh
cd examples/quickstart
python -m pgchangeling --tape calls.jsonl \
    --target slugs:slugify --target slugs:ratio -- -q test_slugs.py
```

Replay the tape on the port:

```sh
pgchangeling replay calls.jsonl -- python port.py
```

Output from this example:

```text
3 of 5 calls match (60.00%).
  slugs:ratio: error (ZeroDivisionError -> ValueError), 1 call(s): e.g. args [1, 0] expected ZeroDivisionError, got ValueError
  slugs:slugify: value ($), 1 call(s): e.g. args ["a  b"] differs at $
```

The exit code is 0 only when every call matches. `--out report.json` writes every group
with its calls.

## The adapter protocol

The port is any program that reads one request per line on stdin:

```json
{"fn": "pkg.mod:function", "args": [1, "a"], "kwargs": {"sep": "_"}}
```

and writes exactly one line back for each, then flushes:

```json
{"result": <any JSON value>}
{"error": "ExceptionTypeName"}
{"unsupported": true}
```

An error matches when its name equals the name of the exception the original raised. When
the tape was recorded with `--state module:NAME`, each request also carries `"state"`: the
named module globals as they stood before the call (sets as sorted lists), so a port can
take them as input.

Keep the adapter simple: one line in, one line out, flush every time, and answer
`unsupported` for a function it does not know.

## Isolation: read this before replaying code you do not trust

By default PGchangeling starts the port (and Mirror starts its servers) as a **plain
subprocess**. The environment is scrubbed: only an allowlist of host variables such as
`PATH`, `HOME` and `LANG` is passed, and a variable whose name looks like a secret (`TOKEN`,
`SECRET`, `API_KEY` and similar) is never passed, even when asked for with `--keep-env`.
**That is not a sandbox.** The program can still read your files and use the network.

If the port was written by someone you do not trust, or by an AI agent, run it inside a
container or a VM, or give PGchangeling a command prefix that isolates it:

```sh
# bubblewrap (Linux): read-only root, no network
pgchangeling replay calls.jsonl \
    --wrap "bwrap --ro-bind / / --dev /dev --proc /proc --unshare-net --" -- ./port

# firejail (Linux)
pgchangeling replay calls.jsonl --wrap "firejail --quiet --net=none --" -- ./port

# Docker (the port must exist inside the image or a mounted folder)
pgchangeling replay calls.jsonl \
    --wrap "docker run --rm -i --network none -v $PWD:/w -w /w my-port-image" -- ./port
```

From Python, pass any object with a `name` and a `wrap(argv)` method as the `runner` of an
`Adapter` or a `ServerPool` (see `src/pgchangeling/runner.py`).

## Verifying a port: coverage, mutants and a manifest

A match rate says the port agrees with the original on the calls in the tapes. Three
commands say how much those tapes are worth.

**Coverage of the original.** `--coverage` on `record` (or `python -m pgchangeling`)
measures branch coverage of the target modules with coverage.py, inside recorded calls
only, plus the module's import. It writes `<tape>.coverage.json` next to the tape: lines and
branches run, and per file the lines and branches that never ran. The tape itself is byte
for byte the same with or without it. coverage.py is an extra:
`pip install "pgchangeling[coverage]"`; without it `--coverage` stops with an error.

```sh
python -m pgchangeling --tape shadow/suite.jsonl --target slugs:slugify \
    --target slugs:ratio --coverage -- -q test_slugs.py
```

**Mutants of the port.** `mutate` changes the port's source one place at a time on a copy
of the tree (the original files are never touched), rebuilds it, and replays every tape. A
mutant is killed when a call that matched on the unchanged port fails; one whose build
fails is unviable and left out of the score; one that stops answering within `--timeout` is
counted as a timeout. The changes are the same in every language: `<` and `<=`, `>` and
`>=`, `==` and `!=` flipped; `+` and `-`, `*` and `/` swapped; `&&` and `||`, `and` and
`or` swapped; `true` and `false` swapped; integer literals plus and minus one; a unary `!`
or `not` removed. A small lexer per language (Python, Go, Rust, TypeScript and JavaScript)
keeps comments and strings out of it. The order is fixed; `--sample N --seed S` runs a
sample and the report says so; `-j` runs mutants in parallel, each worker on its own copy.

```sh
pgchangeling mutate --src 'humanize/*.go' --exclude 'humanize/*_test.go' \
    --build "go build -o adapter ./cmd/adapter" -j 8 --sample 300 --seed 1 \
    --out mutation.json -- ./adapter
```

A surviving mutant is either equivalent (the change does not alter behaviour) or a call the
tapes are missing. The report lists each one; a person decides which, and writes it down.

**The manifest.** `manifest write` records, in `shadow/verification.json`, each tape's
sha256, its calls and how many the port matched (by replaying it, given the port's command
after `--`, or from `replay --out` reports with `--report tape=report.json`). `--coverage`
merges the coverage files and `--mutation mutation.json` the mutation report. Fields a
person wrote (a tape's origin and seed, divergences, a survivor's reason) are kept.
`manifest check` fails when a tape's hash or call count changed, or, given the command, when
the matched count did. The schema ships in the package (`verification.schema.json`).

On the quickstart example, with the two bugs left in, these commands give:

```text
5 mutant(s): 3 killed, 2 survived, 0 unviable, 0 timed out; score 60.0%
  shadow/suite.jsonl kills 3
  survived: port.py:16 '0' -> '1'
  survived: port.py:27 'True' -> 'False'
shadow/suite.jsonl (suite): 5 calls, 3 matched
```

Neither survivor is equivalent. Line 16 is `if b == 0`: no recorded call divides by one,
so `b == 1` goes unnoticed. Line 27 is the `unsupported` answer, and no recorded call names
a function the port lacks. Each one points at a call worth adding to a tape.

On a copy of [pgchangeling-humanize-go](https://github.com/Pushkal-Gupta/pgchangeling-humanize-go)
with its four tapes (42,962 calls), all 1,460 mutants of its Go source (tests and generated
tables left out) took 12 min 23 s with `-j 12` on an Apple M5 Max: 1,033 killed, 356
survived, 62 unviable, 9 timed out, a score of 74.4%. The suite tape alone killed 644; the
random, edge and holdout tapes killed 948, 829 and 1,008. The survivors are not reviewed yet.

## Example ports

Three public ports were checked with PGchangeling. Each repository holds its tapes, so
anyone can replay them. The numbers below are copied from the measurements recorded when
each port was made; they have not been re-measured for this README.

| Port | Calls replayed | Match | Repository |
| --- | --- | --- | --- |
| Python `inflection` into Rust | 736 from its tests, with the global word list on the tape; 4,000 random | 736 of 736; 4,000 of 4,000 | [pgchangeling-inflection](https://github.com/Pushkal-Gupta/pgchangeling-inflection) |
| python-semver into TypeScript | 159 from its tests, 4,229 random, 20,112 holdout, 376 edge cases | 24,876 of 24,876 | [pgchangeling-semver-ts](https://github.com/Pushkal-Gupta/pgchangeling-semver-ts) |
| humanize 4.17.0 (number, file size and list functions) into Go | 475 from its tests, 4,000 random, 18,505 edge cases, 19,982 holdout recorded after the port matched | 42,962 of 42,962 | [pgchangeling-humanize-go](https://github.com/Pushkal-Gupta/pgchangeling-humanize-go) |

What the first two ports taught, from the notes kept while making them:

- The `inflection` port first matched 734 of 736 suite calls. The last two came from a test
  that added a word to a module-level list, called a function, and removed the word again.
  The tape saw the call but not the change to the global, so the honest port answered
  differently. That is why `--state` exists; with the list on the tape, the port matches
  736 of 736.
- A second tape of 4,000 calls on random inputs found a difference the suite never reached:
  case folding of the dotted capital I differs between Python's regex engine and Rust's.
- The `semver` port found two bugs in the recorder, both fixed: a lone surrogate in an
  argument made the whole tape fail to save (such calls are now skipped and counted), and
  recording a classmethod broke calls through its subclasses.

## Limits

- **A replay proves only the inputs that were recorded.** After every tape of the
  `inflection` port matched, a check outside the tapes found that the original answers
  `ordinal("\u0663")` (an Arabic-Indic digit three) with `"rd"` while the port raises an
  error. No tape held a non-ASCII digit, so every replay still passed. It is open as
  [pgchangeling-inflection#1](https://github.com/Pushkal-Gupta/pgchangeling-inflection/issues/1).
  Add random and edge-case tapes, and keep a holdout tape you never fix against.
- A test suite is a thin tape. Suites tend to use positional arguments only, few error
  paths and ASCII inputs.
- The tape sees arguments, results and exception type names. It does not see side effects:
  files, clocks, network calls, or globals not named with `--state`. Record those as setup,
  or report them.
- Only values that survive JSON are recorded. Calls with other values (objects, bytes,
  NaN) are skipped and counted, so a high match rate on a tape with many skips means less.
- Errors are compared by exception type name only, not by message.
- Floats compare with a relative tolerance of 1e-9 and an absolute tolerance of 1e-12.
- The recorder runs in Python, so the original must be Python. The port can be anything.
- Mirror sends requests only to `http://127.0.0.1` and `http://localhost`. Its built-in
  normalization and correctness rules are tuned for OpenAI-style completion APIs.
- Developed and tested on macOS and Linux. Windows is untested.

## Rules for using it honestly

- Never special-case a recorded input. A fix implements the behaviour.
- A stub that makes outputs match without doing the work is not a fix. Whether a mismatch
  is acceptable is a person's decision.

## Mirror in brief

```sh
pgchangeling mirror run --cases examples/mirror/cases.toml --model my-model \
    --side python=http://127.0.0.1:8001 --side rust=http://127.0.0.1:8002
pgchangeling mirror delta reports/base/run.json reports/candidate/run.json
```

A case file is TOML with `[defaults]`, `[[case]]` and `[[sweep]]` tables (see
`examples/mirror/cases.toml` and `src/pgchangeling/mirror/cases.py`). The first side is the
reference. `--serve servers.toml` starts the servers first (see
`examples/mirror/servers.toml`) and stops them afterwards; `--wrap` isolates them as above.
`mirror delta` compares a baseline run with a candidate run and gives a verdict: REGRESSION
when the candidate introduced any correctness discrepancy, USEFUL when it fixed some and
introduced none, NEUTRAL otherwise.

## Contributing

Contributions are welcome, including from people using AI tools. Read
[CONTRIBUTING.md](CONTRIBUTING.md), and [AGENTS.md](AGENTS.md) if an AI agent is doing the
work. Good first issues are labelled `good first issue`.

## License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
