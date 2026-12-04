# Release testing: slugs-port 0.0.0

Port of slugs 0.0.0 to python. Verdict: **fail**, 2026-12-04.

The gate does not pass:

- ep: did not meet its bar (every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer)
- decision: did not meet its bar (every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer)
- usecase: did not meet its bar (every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer)
- errorguess: did not meet its bar (every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer)
- pairwise: did not meet its bar (every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer)
- fuzz: did not meet its bar (every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer)
- mutation: did not meet its bar (the mutation score is reported and every surviving mutant is classified as equivalent or unreachable with a reason)
- static: did not meet its bar (Zero findings at the strict setting on the port, or each one suppressed with a reason; every tool ran.)
- matrix: did not meet its bar (each function has at least the cases its risk level requires (low 5, medium 20, high 50), and every one of them matches)
- regression: did not meet its bar (the impacted functions' calls replay first, then every tape replays, and every call matches)
- pattern: did not meet its bar (every generated case runs on the original and the port gives the same answer)
- oat: did not meet its bar (every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer)

| Technique | Family | Result | Cases | Passed | Measure |
|---|---|---|---:|---:|---|
| ep | black | FAIL | 21 | 15 | cases matching the original: 15 of 21 |
| bva | black | ok | 13 | 13 | cases matching the original: 13 of 13 |
| decision | black | FAIL | 4 | 2 | cases matching the original: 2 of 4 |
| state | black | not applicable | 0 | 0 |  |
| usecase | black | FAIL | 2 | 1 | cases matching the original: 1 of 2 |
| errorguess | black | FAIL | 31 | 28 | cases matching the original: 28 of 31 |
| pairwise | black | FAIL | 16 | 10 | value pairs covered by the rows: 16 of 16 |
| fuzz | black | FAIL | 195 | 121 | cases matching the original: 121 of 195 |
| statement | white | ok | 413 | 413 | lines of the ported functions run on the original: 2 of 2 |
| branch | white | ok | 413 | 413 | branches of the ported functions taken on the original: 0 of 0 |
| path | white | ok | 413 | 413 | basis paths taken (V = cyclomatic complexity per function): 2 of 2 |
| condition | white | ok | 413 | 413 | condition outcomes seen (each atomic condition true and false): 0 of 0 |
| mcc | white | ok | 413 | 413 | condition combinations seen (short-circuit vectors, decisions with at most 4 conditions): 0 of 0 |
| mcdc | white | ok | 413 | 413 | conditions shown to independently affect their decision: 0 of 0 |
| loop | white | ok | 413 | 413 | loop iteration classes reached (0, 1, 2, many): 0 of 0 |
| dataflow | white | ok | 413 | 413 | def-use pairs exercised (all-uses: c-uses, and p-uses per branch): 4 of 4 |
| mutation | white | FAIL | 5 | 3 | mutants killed: 3 of 5 |
| static | white | FAIL | 2 | 0 | open findings (of all findings): 13 of 13 |
| matrix | gray | FAIL | 2 | 0 | functions at the depth their risk requires: 0 of 2 |
| regression | gray | FAIL | 413 | 304 | calls matching on every tape: 304 of 413 |
| pattern | gray | FAIL | 111 | 102 | cases matching the original: 102 of 111 |
| oat | gray | FAIL | 18 | 12 | cases matching the original: 12 of 18 |
| artifact | gray | not applicable | 0 | 0 |  |
| security | gray | ok | 20 | 20 | security checks passed: 2 of 2 |

## Details

### ep

Bar: every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer.
Tape: `shadow/qa/ep.jsonl`. Side: both.

- mismatch slugs:slugify args ["a  b"]: value differs at $
- mismatch slugs:slugify args [" lead"]: value differs at $
- mismatch slugs:slugify args ["trail "]: value differs at $
- mismatch slugs:slugify args ["tab\tsep"]: value differs at $
- mismatch slugs:ratio args [6, 0]: error expected ZeroDivisionError, got ValueError
- and 1 more mismatch(es)

### bva

Bar: every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer.
Tape: `shadow/qa/bva.jsonl`. Side: both.


### decision

Bar: every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer.
Tape: `shadow/qa/decision.jsonl`. Side: both.

- mismatch slugs:slugify args ["a  b"]: value differs at $
- mismatch slugs:ratio args [6, 0]: error expected ZeroDivisionError, got ValueError

### state

Not applicable: The quickstart functions keep no state between calls, so there are no states or transitions to walk.

### usecase

Bar: every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer.
Tape: `shadow/qa/usecase.jsonl`. Side: both.

- mismatch slugs:slugify args ["Release Notes  2026"]: value differs at $

### errorguess

Bar: every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer.
Tape: `shadow/qa/errorguess.jsonl`. Side: both.

- 1 case(s) excluded because the original's arguments or result cannot be written to a JSON tape (inf, NaN, bytes, objects): slugs:ratio guess b=5e-324
- mismatch slugs:slugify args [" "]: value differs at $
- mismatch slugs:slugify args ["x\r\n"]: value differs at $
- mismatch slugs:ratio args [6, -0.0]: error expected ZeroDivisionError, got ValueError

### pairwise

Bar: every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer.
Tape: `shadow/qa/pairwise.jsonl`. Side: both.

- the rows cover 16 of 16 value pairs
- mismatch slugs:slugify args ["a  b", "-"]: value differs at $
- mismatch slugs:slugify args ["a  b", "_"]: value differs at $
- mismatch slugs:ratio args [0.0, 0]: error expected ZeroDivisionError, got ValueError
- mismatch slugs:ratio args [-1000001.0, 0]: error expected ZeroDivisionError, got ValueError
- mismatch slugs:ratio args [1000001.0, 0]: error expected ZeroDivisionError, got ValueError
- and 1 more mismatch(es)

### fuzz

Bar: every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer.
Tape: `shadow/qa/fuzz.jsonl`. Side: both.

- seed 0, 100 case(s) per function
- minimal failing case for slugs:slugify (value): args [" "] kwargs {}
- minimal failing case for slugs:ratio (error): args [0.0, 0.0] kwargs {}
- 5 case(s) excluded because the original's arguments or result cannot be written to a JSON tape (inf, NaN, bytes, objects): slugs:ratio fuzz 1, slugs:ratio fuzz 4, slugs:ratio fuzz 7 ...
- mismatch slugs:slugify args [" lea\u00e9d"]: value differs at $
- mismatch slugs:slugify args ["9 ", "-"]: value differs at $
- mismatch slugs:slugify args ["\\:,\u0300\\\u00a0\uff21\u00e9Z\t1\uff21\n.:b\\1;\u00df-\n: value differs at $
- mismatch slugs:slugify args ["\"\u00e9\u0130/ a\u2028Z\nc\\9:\u0660\u00e9'", "--"]: value differs at $
- mismatch slugs:slugify args ["\n -\u0130ZYZ.;"]: value differs at $
- and 69 more mismatch(es)

### statement

Bar: Every reachable line of each ported function runs on the original under the tapes, or is listed with a reason; the port's unreached lines are listed.
Tape: `shadow/qa/*.jsonl`. Side: both.

- 2 of 2 lines of the ported functions run on the original. On the port (coverage.py --branch): 19 of 34 lines, 5 of 6 branches
- 15 unreached block(s) listed in the detail. Detail: qa/white/statement.json.

### branch

Bar: Every branch of each ported function is taken on the original, or listed with a reason; the port's branch coverage is reported where its tool has it.
Tape: `shadow/qa/*.jsonl`. Side: both.

- 0 of 0 branches of the ported functions taken on the original. The ported functions have none, so the bar holds with nothing to measure. On the port (coverage.py --branch): 19 of 34 lines, 5 of 6 branches
- 15 unreached block(s) listed in the detail. Detail: qa/white/branch.json.

### path

Bar: Each ported function's basis set (V linearly independent paths, McCabe) is taken, or each path not taken is listed with a reason. Full path coverage is infinite once a loop can repeat, so the basis set is the measure.
Tape: `shadow/qa/*.jsonl`. Side: original.

- 2 of 2 basis paths taken (V = cyclomatic complexity per function). 81 call(s) left through an exception or a finally block and are not counted as paths. Detail: qa/white/path.json.

### condition

Bar: Every atomic condition in the ported functions is seen both true and false on the original, or listed with a reason.
Tape: `shadow/qa/*.jsonl`. Side: original.

- 0 of 0 condition outcomes seen (each atomic condition true and false). The ported functions have none, so the bar holds with nothing to measure. Detail: qa/white/condition.json.

### mcc

Bar: Every feasible combination of condition values (as Python's short-circuit evaluation can produce them) is seen for each decision with at most 4 conditions, or listed with a reason; larger decisions are reported.
Tape: `shadow/qa/*.jsonl`. Side: original.

- 0 of 0 condition combinations seen (short-circuit vectors, decisions with at most 4 conditions). The ported functions have none, so the bar holds with nothing to measure. A vector shows T, F or - (not evaluated) per condition. Detail: qa/white/mcc.json.

### mcdc

Bar: Each atomic condition has an independence pair on the original: unique-cause MC/DC (other conditions equal, short-circuited ones as don't-care), else masking MC/DC; or it is listed with a reason. Measured on the original only.
Tape: `shadow/qa/*.jsonl`. Side: original.

- 0 of 0 conditions shown to independently affect their decision. The ported functions have none, so the bar holds with nothing to measure. 0 unique-cause, 0 masking. Measured on the original only: no MC/DC tool for the port's language is wired in. Detail: qa/white/mcdc.json.

### loop

Bar: Each for and while loop in the ported functions runs 0, 1, 2 and many (3 or more) times on the original where feasible; an infeasible class is listed with a reason. Comprehensions are not counted as loops.
Tape: `shadow/qa/*.jsonl`. Side: original.

- 0 of 0 loop iteration classes reached (0, 1, 2, many). The ported functions have none, so the bar holds with nothing to measure. Most iterations seen in one entry: 0. Detail: qa/white/loop.json.

### dataflow

Bar: All-uses: every def-use pair of a local variable in the ported functions is exercised on the original, or listed with a reason (all-defs follows).
Tape: `shadow/qa/*.jsonl`. Side: original.

- 4 of 4 def-use pairs exercised (all-uses: c-uses, and p-uses per branch). All-defs: 4 of 4 definitions reach a use. Detail: qa/white/dataflow.json.

### mutation

Bar: the mutation score is reported and every surviving mutant is classified as equivalent or unreachable with a reason.
Tape: `shadow/qa/*.jsonl`. Side: port.

- 5 mutant(s): 3 killed, 2 survived, 0 unviable, 0 timed out; score 60.0%
- UNCLASSIFIED survivor port.py:16 '0' -> '1'
- UNCLASSIFIED survivor port.py:27 'True' -> 'False'

### static

Bar: Zero findings at the strict setting on the port, or each one suppressed with a reason; every tool ran.

- 13 open finding(s) of 13. ruff ANN201 port.py:11 Missing return type annotation for public function `slugify` ruff ANN001 port.py:11 Missing type annotation for function argument `text` ruff ANN001 port.py:11 Missing type annotation for function argument `sep` ruff E501 port.py:12 Line too long (92 > 88) ruff ANN201 port.py:15 Missing return type annotation for public function `ratio` ruff ANN001 port.py:15 Missing type annotation for function argument `a` ruff ANN001 port.py:15 Missing type annotation for function argument `b` ruff EM101 port.py:17 Exception must not use a string literal, assign to variable first And 5 more. Tools: ruff ruff 0.17.6, mypy mypy 2.4.1 (compiled: yes). Detail: qa/white/static.json.

### matrix

Bar: each function has at least the cases its risk level requires (low 5, medium 20, high 50), and every one of them matches.

- slugs:slugify risk 3x2=6 high: needs 50, has 234, 175 match (SHORT)
- slugs:ratio risk 2x3=6 high: needs 50, has 179, 129 match (SHORT)

### regression

Bar: the impacted functions' calls replay first, then every tape replays, and every call matches.
Tape: `shadow/qa/*.jsonl`. Side: both.

- no release tag yet: every function counts as impacted
- impacted: slugs:slugify, slugs:ratio
- impacted first: 304 of 413 call(s) match
- shadow/qa/decision.jsonl: 2 mismatch(es), first slugs:slugify value differs at $
- shadow/qa/ep.jsonl: 6 mismatch(es), first slugs:slugify value differs at $
- shadow/qa/errorguess.jsonl: 3 mismatch(es), first slugs:slugify value differs at $
- shadow/qa/fuzz-min.jsonl: 2 mismatch(es), first slugs:slugify value differs at $
- shadow/qa/fuzz.jsonl: 74 mismatch(es), first slugs:slugify value differs at $
- shadow/qa/oat.jsonl: 6 mismatch(es), first slugs:slugify value differs at $
- shadow/qa/pairwise.jsonl: 6 mismatch(es), first slugs:slugify value differs at $
- shadow/qa/pattern.jsonl: 9 mismatch(es), first slugs:slugify value differs at $
- shadow/qa/usecase.jsonl: 1 mismatch(es), first slugs:slugify value differs at $
- then everything: 304 of 413 call(s) on 10 tape(s) match

### pattern

Bar: every generated case runs on the original and the port gives the same answer.
Tape: `shadow/qa/pattern.jsonl`. Side: both.

- 1 case(s) excluded because the original's arguments or result cannot be written to a JSON tape (inf, NaN, bytes, objects): slugs:ratio float: b=5e-324
- mismatch slugs:slugify args ["a\n"]: value differs at $
- mismatch slugs:slugify args ["line1\nline2"]: value differs at $
- mismatch slugs:slugify args ["\u00a0x\u00a0"]: value differs at $
- mismatch slugs:slugify args ["\t\u000b\f"]: value differs at $
- mismatch slugs:slugify args ["a\r\nb"]: value differs at $
- and 4 more mismatch(es)

### oat

Bar: every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer.
Tape: `shadow/qa/oat.jsonl`. Side: both.

- slugs:slugify: L9, 9 runs for levels [3, 2]
- slugs:ratio: L9, 9 runs for levels [3, 2]
- mismatch slugs:slugify args ["a  b", "-"]: value differs at $
- mismatch slugs:slugify args ["a  b", "_"]: value differs at $
- mismatch slugs:slugify args ["a  b", "-"]: value differs at $
- mismatch slugs:ratio args [1000001.0, 0]: error expected ZeroDivisionError, got ValueError
- mismatch slugs:ratio args [-1000001.0, 0]: error expected ZeroDivisionError, got ValueError
- and 1 more mismatch(es)

### artifact

Not applicable: The quickstart port is a single script with no package metadata, so there is no release artifact to build or install.

### security

Bar: no known vulnerable dependency, no input taking over 1 s on a 100 KB adversarial string, no crash or hang on a 10 MB input within the time and memory limits, no secret or stray file in the package.

- dependency audit not run: The quickstart port script imports only the Python standard library, so it has no dependencies to audit.
- slugs:slugify text at about 10 MB: answered in 0.7s, peak 274 MiB
- slugs:slugify sep at about 10 MB: answered in 0.1s, peak 97 MiB
- backtracking probe: 16 of 16 adversarial 100 KB input(s) answered within 1s
- package contents not scanned: The quickstart port is a single script with no package metadata, so there is no release artifact to build or install.

## Tools

- coverage: 7.18.0
- coverage.py: coverage.py --branch
- git: git version 2.50.1 (Apple Git-155)
- mypy: mypy 2.4.1 (compiled: yes)
- pgchangeling: 0.3.0
- pydantic: 2.14.4
- python: 3.11.4
- ruff: ruff 0.17.6
- uv: uv 0.13.6 (329bf9448 2026-10-26 aarch64-apple-darwin)
