# Shapeshifter

Shapeshifter checks that a port of a library to another language behaves like the original.
It records real calls to the original, replays them on the port, groups the mismatches, and
reports a match rate.

A port's test suite is not enough proof. A suite covers the paths someone thought to test.
The calls that real work makes cover the paths that actually happen. So Shapeshifter checks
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

It also includes **Mirror** (`shapeshifter.mirror`), the same idea for services: send the
same HTTP requests to two or more local servers that implement one API, normalize away noise
such as ids and timestamps, and report every difference with a correctness flag.

Shapeshifter was built for and is used by [pgremlin](https://pgremlin.com). This repository
holds only the verification tool. The agent that writes ports is not part of it.

## Install

Python 3.11 or newer.

```sh
pip install "shapeshifter[record] @ git+https://github.com/Pushkal-Gupta/shapeshifter"
```

For development, see [CONTRIBUTING.md](CONTRIBUTING.md).

## Quickstart

The `examples/quickstart` folder has a small Python library (`slugs.py`), its tests, and a
stand-in port (`port.py`) with two bugs put in on purpose.

Record a tape while the original's tests run. Use the Python in which the original is
importable, with Shapeshifter and pytest installed in it:

```sh
cd examples/quickstart
python -m shapeshifter --tape calls.jsonl \
    --target slugs:slugify --target slugs:ratio -- -q test_slugs.py
```

Replay the tape on the port:

```sh
shapeshifter replay calls.jsonl -- python port.py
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

By default Shapeshifter starts the port (and Mirror starts its servers) as a **plain
subprocess**. The environment is scrubbed: only an allowlist of host variables such as
`PATH`, `HOME` and `LANG` is passed, and a variable whose name looks like a secret (`TOKEN`,
`SECRET`, `API_KEY` and similar) is never passed, even when asked for with `--keep-env`.
**That is not a sandbox.** The program can still read your files and use the network.

If the port was written by someone you do not trust, or by an AI agent, run it inside a
container or a VM, or give Shapeshifter a command prefix that isolates it:

```sh
# bubblewrap (Linux): read-only root, no network
shapeshifter replay calls.jsonl \
    --wrap "bwrap --ro-bind / / --dev /dev --proc /proc --unshare-net --" -- ./port

# firejail (Linux)
shapeshifter replay calls.jsonl --wrap "firejail --quiet --net=none --" -- ./port

# Docker (the port must exist inside the image or a mounted folder)
shapeshifter replay calls.jsonl \
    --wrap "docker run --rm -i --network none -v $PWD:/w -w /w my-port-image" -- ./port
```

From Python, pass any object with a `name` and a `wrap(argv)` method as the `runner` of an
`Adapter` or a `ServerPool` (see `src/shapeshifter/runner.py`).

## Example ports

Three public ports were checked with Shapeshifter. Each repository holds its tapes, so
anyone can replay them. The numbers below are copied from the measurements recorded when
each port was made; they have not been re-measured for this README.

| Port | Calls replayed | Match | Repository |
| --- | --- | --- | --- |
| Python `inflection` into Rust | 736 from its tests, with the global word list on the tape; 4,000 random | 736 of 736; 4,000 of 4,000 | [shapeshift-inflection](https://github.com/Pushkal-Gupta/shapeshift-inflection) |
| python-semver into TypeScript | 159 from its tests, 4,229 random, 20,112 holdout, 376 edge cases | 24,876 of 24,876 | [shapeshift-semver-ts](https://github.com/Pushkal-Gupta/shapeshift-semver-ts) |
| humanize 4.17.0 (number, file size and list functions) into Go | 475 from its tests, 4,000 random, 18,505 edge cases, 19,982 holdout recorded after the port matched | 42,962 of 42,962 | [shapeshift-humanize-go](https://github.com/Pushkal-Gupta/shapeshift-humanize-go) |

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
  [shapeshift-inflection#1](https://github.com/Pushkal-Gupta/shapeshift-inflection/issues/1).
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
shapeshifter mirror run --cases examples/mirror/cases.toml --model my-model \
    --side python=http://127.0.0.1:8001 --side rust=http://127.0.0.1:8002
shapeshifter mirror delta reports/base/run.json reports/candidate/run.json
```

A case file is TOML with `[defaults]`, `[[case]]` and `[[sweep]]` tables (see
`examples/mirror/cases.toml` and `src/shapeshifter/mirror/cases.py`). The first side is the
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
