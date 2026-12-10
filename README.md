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
and `python -m pgchangeling ...`. Three extras add optional parts. `record` installs pytest,
which `pgchangeling record` uses to run the original's tests, `coverage` installs
coverage.py for `--coverage`, and `qa` installs coverage.py, ruff and mypy, which
`pgchangeling qa run` needs (see [Release testing](#release-testing)):

```sh
pip install "pgchangeling[record,coverage]"
pip install 'pgchangeling[qa]'
uv tool install 'pgchangeling[qa]'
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

The same replay from Python, with a port written inline that adds its two arguments:

```python
import sys

from pgchangeling import Adapter, Call, cluster, match_rate, replay

port = ("import json, sys\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    print(json.dumps({'result': sum(req['args'])}), flush=True)\n")
tape = [Call(fn="m:add", args=[1, 2], result=3),
        Call(fn="m:add", args=[0.1, 0.2], result=0.30000000000000004),
        Call(fn="m:add", args=[2, 2], result=5)]
results = replay(tape, Adapter([sys.executable, "-c", port]))
assert [r.kind for r in results] == ["match", "match", "value"]
assert match_rate(results) == 2 / 3
(group,) = cluster(results)
assert group.summary == "m:add: value ($), 1 call(s)"
```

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
person wrote (a tape's origin and seed, divergences, a survivor's reason) are kept. A
survivor's reason stays with its own mutant: file, line, column and change, since two
mutants on one line with one change differ only in their column; an old reason written
without a column moves only when one mutant fits it. Coverage is kept per tape file, so two
tapes with one role stay apart.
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

## Fresh inputs: test the port on calls its builder never chose

A port's tapes come from generators its builder wrote, so they share the builder's blind
spots. An independent audit of six ports found real bugs in two that matched every tape
and had a reviewed mutation score of 100%, all where Python's own behaviour decides the
answer: the 4,300-digit limit of `int()`, the Unicode database version, dict key order and
the recursion limit. `fresh` checks a port where nobody tuned it.

```sh
pgchangeling fresh spec.py --out fresh.json -- ./adapter
```

- **A spec, not the tapes.** `spec.py` lists the original's public functions, written from
  its documentation and the adapter protocol only: `FUNCTIONS = [Fn("pkg:fn",
  params=["int|numstr"]), ...]`. A parameter's domain is one or more of `int`, `float`,
  `bool`, `none`, `str`, `numstr` (text read as a number), `list`, `dict` and `any`. Where
  the domain says too little (a version string, a graph), `gen=` gives a generator of
  valid calls; `probes=` adds named edge cases of the library's own; `sweep=` says where
  a character goes for the code point sweep. `examples/fresh/` has the specs for six ports.
- **New seeds.** The random calls use a seed chosen at run time, printed with the report;
  `--seed` repeats a run.
- **The probe library** (`pgchangeling.probes`) runs on every parameter of every port:
  strings of 4,300 and 4,301 digits (signed, padded, with `_`, in other scripts), big ints,
  floats at their limits and signed zero, every Unicode decimal digit and every character
  Python counts as space, case edge cases, control characters, a character of each UTF-8
  length at each position of a text, regular expression syntax and character classes
  (`[\d]`, `[\n]`, `[\q]`), dicts whose key order a JavaScript object would change,
  lists nested past the recursion limit, empty and negative values and a value of every
  type the parameter does not take.
- **A code point sweep** of every text parameter, one code point per call: planes 0 to 3
  and 14 by default (`--sweep full` for all), where every character assigned so far lives.
- **Recorded in this Python**, the reference, through the recorder's own wrapper and at
  the depth the port's tapes were recorded at, so a recursion limit is met where the tapes
  met it. Every tape is recorded through the recorder, whose wrapper is one frame under the
  call (a recursive target calls itself through it too). `fresh` installs the same wrapper
  and records each call as if it came from a script's top level; a spec whose tapes were
  recorded from a function the script calls, such as a `main()`, says so with
  `CALLER_FRAMES = 1`. Each call runs in a thread with a large stack, with the recursion
  limit moved by exactly the frames the stage itself adds. Run `fresh` under the Python the
  port's README names.
- **Every disagreement** is grouped by function, input class (`random`, `probe:<name>`,
  `sweep`) and kind, and gets a minimal reproducer: the input is shrunk while it still
  disagrees the same way. The call is then recorded again in `--layouts` fresh processes
  with other hash seeds and memory layouts. When the original disagrees with itself and the
  port gives one of its answers, the group is explained.
- **The gate.** `fresh` exits 0 only when every group is explained (by that check, or by a
  person: `--explain accepted.json`, a list of `{fn, source, kind, sub, reason}`), the
  agreement is at least `--min-agreement` (99.9%) and at least `--min-calls` (10,000)
  calls ran. Agreement is printed with a Wilson 95% interval.

**Unicode pinning.** A port that takes case mapping, normalisation, digits or whitespace
from its own language (Rust std, Go's `unicode`, ICU in Node) follows that language's
Unicode version, and its answers change with the toolchain that builds it. Generate every
such table from the reference Python's `unicodedata`, never from the target's standard
library or ICU, and name the reference Python and its Unicode version in the README. The
build-time check:

```sh
pgchangeling unicode-check spec.py --expect-unicode 16.0.0 --readme README.md -- ./adapter
```

sweeps the code points through every text parameter, lists each one where the port
differs with what the reference `unicodedata` says of it (a code point unassigned there
but answered as a letter by the port means a newer table), and fails on any difference,
on a reference Python with another Unicode version, and on a README that does not name it.

**Exact mode.** `replay --exact` (and `fresh --exact`) compares the type and repr of every
value, and the order of every dict's keys, instead of numbers within a tolerance: `1` is not
`1.0`, `0.0` is not `-0.0`, and floats must agree to the last bit.

**Faithful recording.** The recorder skips and counts a call whose arguments would not come
back from JSON as the same types: a tuple (it would come back a list), a dict key that is
not a string, a subclass such as an `IntEnum`. Before this, `intcomma((1, 2))` was recorded
as `intcomma([[1, 2]])` with the result `"(1, 2)"`, which that call does not give.

## Quality gates: blind review, API coverage, README check and the release gate

A mutation score says the tapes catch most changes; it says nothing about the survivors a
person then labels. The audit of six ports found two such labels wrong in one port: a
mutant the port's own unit test kills, and one a compact JSON request kills, were both
called equivalent. These four commands check the labels, the API and the README, and gate
a release on all of them.

**Blind review of survivors.**

```sh
pgchangeling review --src 'src/*.rs' --build "cargo build --release" \
    --test "cargo test --release --lib" --spec qa/spec.toml --out review.json \
    -- target/release/adapter
```

The review sees each survivor's place and change (from the manifest, and from
`[[survivor]]` tables in `--spec`), never the reason written for it. For each one it
builds the mutant on a copy of the tree, then:

1. **probes** it with generated calls (`--generated`, 5,000 by default), answered by the
   unchanged port and the mutant. Each is a recorded call with one or two places changed,
   the call's state included: values from the probe library (a character of two, three and
   four bytes in UTF-8 at each position of a text, regular expression syntax and character
   classes, boundary numbers), values near the old one (numbers moved and flipped, text
   emptied, doubled and padded, lists and dicts emptied and reordered, an element added to
   a list), and two places changed together where a pattern and a text, or a wide character
   and a flag beside it, decide the answer. `--functions spec.py` (a fresh-input spec) adds
   a base call for each public function it lists, so a function no tape calls is probed
   too. A difference is a call the tapes lack: *killed by probe*.
2. sends recorded calls in spellings the replay never uses: compact separators, raw
   UTF-8, keys in another order. A difference there is *out of reach*: the port can be
   told apart, but not by a replay.
3. runs the port's own tests (`--test`). A failure is *killed by tests*.
4. Otherwise the mutant is *equivalent*, as far as the review can tell.

Only then are the reasons read, and each is marked as agreeing, refuted, unexplained (no
reason) or stale (the mutant is not in the current source). A claim of equivalence is
refuted by any of the three kills; a claim of "out of reach" is refuted by a probe. The
command exits 1 on any refuted, unexplained or stale survivor, and reports the refutation
rate of equivalence claims. "Out of reach" is its own label, never counted as equivalent,
and the reviewed score counts neither as killed: killed / (killed + survived - equivalent
by review).

**API coverage.**

```sh
pgchangeling api --python python3.12 --module semver --src 'semver-ts/src/*.ts' \
    --exclude semver-ts/src/adapter.ts --build "cd semver-ts && npx tsc -p ." \
    --out api.json -- node semver-ts/dist/adapter.js
```

It lists the original's public names by importing it in the reference Python (`__all__`
when there is one; the methods, properties and operator methods of public classes), reads
the port's public names from its Rust, Go or TypeScript source (a trait such as
`PartialOrd` counts as `__lt__`; `bump_major` meets `bumpMajor`), and marks each name
ported, ported through the adapter only, or missing, with its tape calls. It prints one
line for the README, for example "API coverage: 32 of 53 public callables of the original
ported, 14 called by name on a tape; not ported: ...".

It also finds answers the adapter computes without the port. For each port function a
tape calls by name it builds the port with that function failing at its first line, and
then with every public library function failing at once, and replays the function's calls.
A recorded result that still matches in the first build while others fail means the
adapter answers part of the calls without the function (flagged); one that still matches
in the second was computed by the adapter alone (flagged). A function every call bypasses
is reported, not flagged: the adapter reaches the library through another entry point.

**README check.**

```sh
pgchangeling readme-check --api api.json
```

It compares the README's claims with the manifest, the tapes and the API report: install
lines against the package's version, tape tables and "replaying N calls recorded" against
the tapes, the reference Python and its Unicode version, the last mutation figures and
"N mutants survive that a call could kill" against the manifest, "answers `unsupported`
for a float, list or dict" against calls the tapes hold, names called not ported, names
missing from the port that no line declares, functions the adapter partly computes that
no line mentions, and the generated API line. Any finding exits 1.

**Release gate and ledger.**

```sh
pgchangeling release-check --fresh-cmd "pgchangeling fresh spec.py -- ./adapter" --record
pgchangeling ledger release 0.2.0
pgchangeling ledger defect 0.2.0 "ordinal('1'*4301) answers 'th'; Python raises ValueError"
pgchangeling ledger show */shadow/ledger.jsonl
```

`release-check` allows a release only when five stages pass: the manifest still matches
the tapes; the fresh-input stage passes (`--fresh-cmd`, or its report in
`shadow/fresh.json`; with neither it is required and missing); a blind review of the
current source covers every survivor with none refuted, unexplained or stale
(`shadow/review.json`); an API report of the current source is present
(`shadow/api.json`); and the README check finds nothing. `--record` writes the verdict to
`shadow/ledger.jsonl`. `ledger release` refuses a version the gate has not allowed
(`--ungated` records a release made before the gate existed), `ledger defect` records a
defect found after a release, and `ledger show` gives each port's record and the pipeline's
rate of reliable ports (newest release gated, no defect since) with a Wilson 95% interval.

## Release testing

`pgchangeling qa` runs 24 testing techniques against a port, writes one report per package,
and gates the release on it. The Python original is the oracle: every black-box and
gray-box case is called on the original through the recorder, saved as a tape under
`shadow/qa/<id>.jsonl`, and replayed on the port, which must give the same answer.

It needs the `qa` extra: coverage.py for the white-box measures, and ruff and mypy for
`static` on a Python port. Install it with one of:

```sh
pip install 'pgchangeling[qa]'
uv tool install 'pgchangeling[qa]'
```

Without them `qa run` names the missing tools before it starts, and the techniques that
need them fail with the reason.

```sh
pgchangeling qa run          # every technique; writes qa/report.json and qa/REPORT.md
pgchangeling qa run --only ep,bva --port-cmd "python port.py"
pgchangeling qa check        # exits non-zero unless the gate passes
pgchangeling qa report       # writes qa/REPORT.md again from qa/report.json
```

The cases come from a spec, `qa/spec.toml`, that declares each ported function: its
parameters with types and domains, equivalence classes (valid and invalid), boundaries,
decision rules (conditions to the expected outcome), error guesses, a risk rating, and for
the package, use-case call sequences, state machines and defect patterns. The full format is
in the docstring of `pgchangeling.qa.spec`; `examples/quickstart/qa/spec.toml` is a working
one.

| Family | Techniques |
|---|---|
| Black box | equivalence partitioning (`ep`), boundary values (`bva`), decision tables (`decision`), state transitions (`state`), use cases (`usecase`), error guessing (`errorguess`), pairwise (`pairwise`, an IPOG covering array), fuzzing (`fuzz`, seeded, with shrinking) |
| White box | `statement`, `branch`, `path` (basis paths), `condition`, `mcc`, `mcdc`, `loop`, `dataflow`, `mutation`, `static` |
| Gray box | risk matrix (`matrix`), targeted regression (`regression`), bug-class patterns (`pattern`), orthogonal arrays (`oat`: L4, L8, L9, L16, L18, L27), the installed artifact (`artifact`), security (`security`) |

Some details that matter when reading a report:

- **Determinism.** Every generator gives the same cases for the same spec and seed. Fuzzing
  takes `--seed`; each mismatch it finds is shrunk to a smaller call that still mismatches
  and saved to `shadow/qa/fuzz-min.jsonl`.
- **Sequences.** Use cases and state-machine walks run on a fresh copy of the original's
  modules and a fresh port process, so state never leaks from one sequence to the next.
- **What cannot be compared.** A case whose arguments or result cannot be written to a JSON
  tape (infinity, NaN, bytes, objects) is excluded and listed by name in the report. It is
  never counted as a match.
- **The artifact.** `artifact` builds the real release artifact (a wheel with `uv build`,
  `cargo package`, `npm pack`, or a Go module zip of the files git tracks), installs it in a
  fresh temporary place, and replays every tape and runs the README examples against the
  installed copy, never the source tree. `[artifact]` in the spec sets the serve command.
- **Security.** A dependency audit (pip-audit, cargo audit, npm audit or govulncheck), a
  probe with 100 KB adversarial strings that fails any call over 1 s, 10 MB inputs under a
  time and memory limit, and a scan of the artifact for secrets and files that should not
  ship. `--install-tools` fetches a missing audit tool from its official registry; without
  it, a missing tool fails the check instead of passing it.
- **Mutation.** It reuses `pgchangeling mutate` with every tape. Each surviving mutant must
  be classified in the spec (`[[survivor]]`, equivalent or unreachable, with a reason).

**The gate.** `qa check` fails unless all 24 ids are in the report and each one either met
its bar or is marked not applicable with a reason of at least one sentence
(`[not_applicable]` in the spec). A missing technique, a failed one, or a reasonless
"not applicable" each fail it. A technique that needs the port never passes without one.

The quickstart's report was made with 100 fuzz cases per function and the default seed 0:

```sh
cd examples/quickstart
pgchangeling qa run --fuzz-cases 100 --seed 0
```

On the quickstart, with its two planted bugs, `qa run` ends with verdict `fail`. Bugs show
up in `ep`, `decision`, `usecase`, `errorguess`, `pairwise`, `fuzz`, `oat`, `pattern` and
`regression`. The fuzzer shrinks the whitespace bug to `slugify(" ")` and the division bug
to `ratio(0.0, 0.0)`. `state` and `artifact` are marked not applicable, because the
functions keep no state and the port is one script with no package.

### Release testing of pgchangeling itself

pgchangeling has no original to record, so its own release tests use its documented
behaviour as the oracle: `qa/oracle/documented.py` is a second implementation of what this
README, the CHANGELOG and the docstrings promise for comparing values, judging an answer,
the match rate, grouping, reading and writing tapes, recording, the scrubbed environment,
command prefixes and a replay against a real child process. Every case is recorded on it
and replayed on the real functions (`qa/port/units.py`, served by `qa/port/serve.py`); the
white-box measures are taken on the real functions while every tape replays through them
(`qa/white_harness.py`), so in the table below "on the original" in a white-box metric
means on pgchangeling's own functions. The 8 surviving mutants are each classified as
equivalent, with the reason, in `qa/spec.toml`. `qa/run.sh` runs everything and
`qa/REPORT.md` is the full report.

| Technique | Cases | Result | Metric |
|---|---|---|---|
| Equivalence partitioning (`ep`) | 182 | pass | cases matching the original: 182 of 182 |
| Boundary values (`bva`) | 23 | pass | cases matching the original: 23 of 23 |
| Decision table (`decision`) | 49 | pass | cases matching the original: 49 of 49 |
| State transitions (`state`) | 30 | pass | transitions exercised: 10 of 10 |
| Use cases (`usecase`) | 13 | pass | cases matching the original: 13 of 13 |
| Error guessing (`errorguess`) | 114 | pass | cases matching the original: 114 of 114 |
| Pairwise (`pairwise`) | 145 | pass | value pairs covered by the rows: 133 of 133 |
| Fuzzing (`fuzz`) | 2,200 | pass | cases matching the original: 2,200 of 2,200 |
| Statement coverage (`statement`) | 2,921 | pass | lines of the ported functions run on the original: 96 of 97 |
| Branch coverage (`branch`) | 2,921 | pass | branches of the ported functions taken on the original: 50 of 50 |
| Basis paths (`path`) | 2,921 | pass | basis paths taken (V = cyclomatic complexity per function): 35 of 35 |
| Condition coverage (`condition`) | 2,921 | pass | condition outcomes seen (each atomic condition true and false): 86 of 92 |
| Multiple condition (`mcc`) | 2,921 | pass | condition combinations seen (short-circuit vectors, decisions with at most 4 conditions): 74 of 80 |
| MC/DC (`mcdc`) | 2,921 | pass | conditions shown to independently affect their decision: 36 of 46 |
| Loop testing (`loop`) | 2,921 | pass | loop iteration classes reached (0, 1, 2, many): 16 of 16 |
| Data flow (all-uses) (`dataflow`) | 2,921 | pass | def-use pairs exercised (all-uses: c-uses, and p-uses per branch): 150 of 158 |
| Mutation (`mutation`) | 77 | pass | mutants killed: 69 of 77 |
| Static analysis (`static`) | 2 | pass | open findings (of all findings): 0 of 54 |
| Risk matrix (`matrix`) | 11 | pass | functions at the depth their risk requires: 11 of 11 |
| Targeted regression (`regression`) | 2,921 | pass | calls matching on every tape: 2,921 of 2,921 |
| Defect patterns (`pattern`) | 115 | pass | cases matching the original: 115 of 115 |
| Orthogonal arrays (`oat`) | 49 | pass | cases matching the original: 49 of 49 |
| Installed artifact (`artifact`) | 2,922 | pass | tape calls and examples passing on the installed artifact: 2,922 of 2,922 |
| Security (`security`) | 33 | pass | security checks passed: 4 of 4 |

They found two bugs in pgchangeling, both fixed with a test that failed first. `cluster`
cut a value mismatch's path at the last `" at "`, so dict keys `"x at y"` and `"q at y"`
fell into one group (error guessing on `cluster`). The security probe timed a port's
start-up together with its first answer, so a call that takes 2 ms failed the 1 s limit on
a busy machine (it now warms the port up first). Running the techniques on the other ports
found three more in this engine, also fixed: a re-exported function could not be measured,
TypeScript README examples were not run, and a package in a subfolder could not be audited
or mutated.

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
  NaN, and arguments whose type JSON would change, such as tuples) are skipped and
  counted, so a high match rate on a tape with many skips means less. A tuple in a result
  is still recorded as a list.
- Errors are compared by exception type name only, not by message.
- Floats compare with a relative tolerance of 1e-9 and an absolute tolerance of 1e-12,
  unless `--exact` is given.
- `fresh` records each call as if it were made from a script's top level. Near the
  recursion limit the original's answer depends on the caller's stack depth, so a port
  that emulates the limit matches only that depth.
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
