# Changelog

All notable changes to this project are written down here. Versions follow
[semantic versioning](https://semver.org/).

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

[0.2.0]: https://github.com/Pushkal-Gupta/pgchangeling/releases/tag/v0.2.0
[0.1.0]: https://github.com/Pushkal-Gupta/pgchangeling/commit/eeedf30
