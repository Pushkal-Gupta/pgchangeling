# Changelog

All notable changes to this project are written down here. Versions follow
[semantic versioning](https://semver.org/).

## [Unreleased]

### Added

- `pgchangeling fresh`: tests a port on inputs its builder never chose (a spec of the
  original's public functions, new seeds, the shared probe library and a code point sweep),
  recorded in the reference Python, with a minimal reproducer and a check for an original
  that varies with hash seed and memory layout for every disagreement, and a Wilson 95%
  interval. It fails on any disagreement not explained.
- `pgchangeling.probes`: the probe library (the 4,300-digit limit, Unicode digits,
  whitespace and case, dict order, recursion depth, float limits and signed zero, wrong
  types).
- `pgchangeling unicode-check`: a build-time check that a port's Unicode behaviour is the
  reference Python's, and that the README names that Unicode version.
- `replay --exact` and `fresh --exact`: compare types, reprs and dict key order.
- `replay(..., window=N)` streams requests to the port; much faster on long tapes.
- `examples/fresh/`: specs for six ports.

### Changed

- The recorder skips and counts a call whose arguments would change type through JSON (a
  tuple, a non-string dict key, a subclass of a JSON type), and one too deeply nested for
  JSON, instead of recording arguments that do not give the recorded result or raising.

## [0.3.0] - 2026-12-03

A feature release: it adds `pgchangeling qa`, release testing for a port. Nothing is
removed, and tapes, reports and case files keep their format.

### Added

- `pgchangeling qa run`, `qa check` and `qa report`: release testing with 24 techniques
  (black box, white box and gray box), one report per package in `qa/report.json` and
  `qa/REPORT.md`, and a gate that fails unless every technique met its bar or is marked not
  applicable with a reason.
- A `qa` extra (coverage.py, ruff, mypy) for `pgchangeling qa run`, which names any of
  them that is missing before it starts.
- `qa/spec.toml`, a per-package spec of the ported functions (parameters, domains,
  equivalence classes, boundaries, decision rules, use cases, state machines, error
  guesses, defect patterns and risk ratings), and generators that derive cases from it.
  Every case is recorded on the original as a tape and replayed on the port.
- Pairwise cases from an IPOG covering array, orthogonal-array cases from L4, L8, L9, L16,
  L18 and L27, and seeded fuzzing that shrinks each mismatch to a smaller failing call.
- Artifact testing: build the wheel, crate, npm tarball or Go module zip, install it in a
  fresh place, and replay the tapes and README examples against the installed copy.
- Security checks: a dependency audit, a catastrophic-backtracking probe with 100 KB
  inputs, 10 MB inputs under time and memory limits, and a scan of the artifact for secrets
  and stray files.

### Fixed

- Mutation testing in `qa` runs a Python port with `-B`. Without it, a mutant of the same
  size written and restored within one second could run stale cached bytecode. On the test
  fixture, three runs without it gave 9, 10 and 10 survivors, and three runs with it gave 9
  each time. `pgchangeling mutate` itself is unchanged; pass `python -B` in its replay
  command for a Python port.
- `cluster` cut a value mismatch's path at the last `" at "` in it, so two dict keys such
  as `"x at y"` and `"q at y"` fell into one group. It now cuts at the first. Found by
  running the release tests on pgchangeling itself (`qa/`).
- `qa`: the white-box instrumenter put its runtime in the package named by the target, not
  in the module that defines the function, so a function a package re-exports (such as
  `semver.compare` from `semver._deprecated`) failed with `NameError`.
- `qa`: the white-box measures replay the suite tapes in `shadow/` as well as the technique
  tapes in `shadow/qa/`, as regression, mutation and artifact already did.
- `qa`, node packages: README examples fenced as TypeScript now run (with Node's type
  stripping), each `expr; // value` line is checked as an assertion, the dependency audit
  reads the installed package's `package.json` when the repository root has none, and
  each mutant's copy links the `node_modules` folders it needs to build.
- `qa` security: the backtracking and big-input probes timed a port's start-up along with
  its first answer, so a Python port that took over a second to import its libraries on a
  busy machine failed the 1 s limit on a call that took 2 ms. Each new port process now
  answers one untimed request first.
- `qa/spec.toml` can write a value TOML cannot hold (null, an integer past 64 bits) as
  `{ "$json" = "..." }`.
- `qa`: the white-box reports in `qa/white/` recorded command lines with absolute paths.
  Paths under the package root are now written relative to it and the home folder as `~`.
- `qa` security: the scan for secrets, stray files and personal paths read only the wheel.
  For a Python package it now reads the sdist too.

## [0.2.0] - 2026-12-03

The first version published on PyPI.

### Changed

- The project is renamed from Shapeshifter to PGchangeling. The import is `pgchangeling`,
  the command is `pgchangeling`, `python -m pgchangeling` records a tape, and the PyPI
  name is `pgchangeling`. There is no `shapeshifter` alias: replace the old name in imports
  and scripts. Tapes, reports and case files keep their format.
- Mirror's default server log folder is now `<tmp>/pgchangeling/mirror-logs`.

### Added

- `record --coverage` (and `python -m pgchangeling --coverage`) writes branch coverage of the
  original, measured inside recorded calls only, to `<tape>.coverage.json`. It needs the
  `coverage` extra.
- `pgchangeling mutate` makes mutants of the port's source one change at a time on a copy of
  the tree, rebuilds, replays every tape, and reports killed, survived, unviable and timed
  out mutants. Python, Go, Rust, TypeScript and JavaScript are supported.
- `pgchangeling manifest write` and `manifest check` record and check each tape's hash, call
  count and matched count in `shadow/verification.json`. Without `--port`, the port's name
  is the folder name with a `pgchangeling-` prefix removed. The JSON schema ships in the
  package.
- Install with `pip install pgchangeling` or `uv tool install pgchangeling`.

### Fixed

- Two whole numbers now compare exactly. Before, they went through the float tolerance, so
  `2**53 + 1` and `2**53` counted as a match.
- A whole number too large for a float (past about 1e308) no longer crashes a replay when it
  is compared with a float. It counts as a mismatch.

## [0.1.0] - 2026-12-02

The first public version, installed from GitHub. It was not tagged.

### Added

- Record calls to a Python library while its tests run, replay them on a port in any
  language over a one-line JSON protocol, group the mismatches and report a match rate.
- `--state` records named module globals with each call.
- A scrubbed environment for the port and `--wrap` to run it under an isolating prefix.
- Mirror: send the same HTTP requests to two or more local servers, normalize the noise,
  and report every difference; `mirror delta` compares two runs.

[0.3.0]: https://github.com/Pushkal-Gupta/pgchangeling/releases/tag/v0.3.0
[0.2.0]: https://github.com/Pushkal-Gupta/pgchangeling/releases/tag/v0.2.0
[0.1.0]: https://github.com/Pushkal-Gupta/pgchangeling/commit/eeedf30
