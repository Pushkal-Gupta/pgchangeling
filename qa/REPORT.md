# Release testing: pgchangeling 0.3.0

Port of none: the documented behaviour (qa/oracle/documented.py) README, CHANGELOG and docstrings of 0.3.0 to python. Verdict: **pass**, 2026-12-04.

| Technique | Family | Result | Cases | Passed | Measure |
|---|---|---|---:|---:|---|
| ep | black | ok | 182 | 182 | cases matching the original: 182 of 182 |
| bva | black | ok | 23 | 23 | cases matching the original: 23 of 23 |
| decision | black | ok | 49 | 49 | cases matching the original: 49 of 49 |
| state | black | ok | 30 | 30 | transitions exercised: 10 of 10 |
| usecase | black | ok | 13 | 13 | cases matching the original: 13 of 13 |
| errorguess | black | ok | 114 | 114 | cases matching the original: 114 of 114 |
| pairwise | black | ok | 145 | 145 | value pairs covered by the rows: 133 of 133 |
| fuzz | black | ok | 2200 | 2200 | cases matching the original: 2200 of 2200 |
| statement | white | ok | 2921 | 2921 | lines of the ported functions run on the original: 96 of 97 |
| branch | white | ok | 2921 | 2921 | branches of the ported functions taken on the original: 50 of 50 |
| path | white | ok | 2921 | 2921 | basis paths taken (V = cyclomatic complexity per function): 35 of 35 |
| condition | white | ok | 2921 | 2921 | condition outcomes seen (each atomic condition true and false): 86 of 92 |
| mcc | white | ok | 2921 | 2921 | condition combinations seen (short-circuit vectors, decisions with at most 4 conditions): 74 of 80 |
| mcdc | white | ok | 2921 | 2921 | conditions shown to independently affect their decision: 36 of 46 |
| loop | white | ok | 2921 | 2921 | loop iteration classes reached (0, 1, 2, many): 16 of 16 |
| dataflow | white | ok | 2921 | 2921 | def-use pairs exercised (all-uses: c-uses, and p-uses per branch): 150 of 158 |
| mutation | white | ok | 77 | 69 | mutants killed: 69 of 77 |
| static | white | ok | 2 | 2 | open findings (of all findings): 0 of 54 |
| matrix | gray | ok | 11 | 11 | functions at the depth their risk requires: 11 of 11 |
| regression | gray | ok | 2921 | 2921 | calls matching on every tape: 2921 of 2921 |
| pattern | gray | ok | 115 | 115 | cases matching the original: 115 of 115 |
| oat | gray | ok | 49 | 49 | cases matching the original: 49 of 49 |
| artifact | gray | ok | 2922 | 2922 | tape calls and examples passing on the installed artifact: 2922 of 2922 |
| security | gray | ok | 33 | 33 | security checks passed: 4 of 4 |

## Details

### ep

Bar: every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer.
Tape: `shadow/qa/ep.jsonl`. Side: both.


### bva

Bar: every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer.
Tape: `shadow/qa/bva.jsonl`. Side: both.


### decision

Bar: every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer.
Tape: `shadow/qa/decision.jsonl`. Side: both.


### state

Bar: every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer.
Tape: `shadow/qa/state.jsonl`. Side: both.


### usecase

Bar: every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer.
Tape: `shadow/qa/usecase.jsonl`. Side: both.


### errorguess

Bar: every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer.
Tape: `shadow/qa/errorguess.jsonl`. Side: both.


### pairwise

Bar: every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer.
Tape: `shadow/qa/pairwise.jsonl`. Side: both.

- the rows cover 133 of 133 value pairs

### fuzz

Bar: every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer.
Tape: `shadow/qa/fuzz.jsonl`. Side: both.

- seed 0, 200 case(s) per function

### statement

Bar: Every reachable line of each ported function runs on the original under the tapes, or is listed with a reason; the port's unreached lines are listed.
Tape: `shadow/qa/*.jsonl`. Side: both.

- 96 of 97 lines of the ported functions run on the original. Unreached, 0 without a reason: src/pgchangeling/__init__.py:310. On the port (coverage.py --branch): 266 of 5581 lines, 80 of 2116 branches
- 5315 unreached block(s) listed in the detail. Detail: qa/white/statement.json.

### branch

Bar: Every branch of each ported function is taken on the original, or listed with a reason; the port's branch coverage is reported where its tool has it.
Tape: `shadow/qa/*.jsonl`. Side: both.

- 50 of 50 branches of the ported functions taken on the original. On the port (coverage.py --branch): 266 of 5581 lines, 80 of 2116 branches
- 5315 unreached block(s) listed in the detail. Detail: qa/white/branch.json.

### path

Bar: Each ported function's basis set (V linearly independent paths, McCabe) is taken, or each path not taken is listed with a reason. Full path coverage is infinite once a loop can repeat, so the basis set is the measure.
Tape: `shadow/qa/*.jsonl`. Side: original.

- 35 of 35 basis paths taken (V = cyclomatic complexity per function). 168 call(s) left through an exception or a finally block and are not counted as paths. Detail: qa/white/path.json.

### condition

Bar: Every atomic condition in the ported functions is seen both true and false on the original, or listed with a reason.
Tape: `shadow/qa/*.jsonl`. Side: original.

- 86 of 92 condition outcomes seen (each atomic condition true and false). Unreached, 0 without a reason: pgchangeling:_close@L234d1c2:true, pgchangeling:_judge@L269d3c1:false, pgchangeling:replay@L284d0c0:false, pgchangeling:replay@L284d0c1:false, pgchangeling:cluster@L344d2c1:false, pgchangeling:cluster@L344d3c1:false. Detail: qa/white/condition.json.

### mcc

Bar: Every feasible combination of condition values (as Python's short-circuit evaluation can produce them) is seen for each decision with at most 4 conditions, or listed with a reason; larger decisions are reported.
Tape: `shadow/qa/*.jsonl`. Side: original.

- 74 of 80 condition combinations seen (short-circuit vectors, decisions with at most 4 conditions). Unreached, 0 without a reason: pgchangeling:_close@L234d1:FTT, pgchangeling:_judge@L269d3:FF, pgchangeling:replay@L284d0:F-, pgchangeling:replay@L284d0:TF, pgchangeling:cluster@L344d2:FF, pgchangeling:cluster@L344d3:FF. A vector shows T, F or - (not evaluated) per condition. Detail: qa/white/mcc.json.

### mcdc

Bar: Each atomic condition has an independence pair on the original: unique-cause MC/DC (other conditions equal, short-circuited ones as don't-care), else masking MC/DC; or it is listed with a reason. Measured on the original only.
Tape: `shadow/qa/*.jsonl`. Side: original.

- 36 of 46 conditions shown to independently affect their decision. Unreached, 0 without a reason: pgchangeling:_close@L234d1c1:mcdc, pgchangeling:_close@L234d1c2:mcdc, pgchangeling:_judge@L269d3c0:mcdc, pgchangeling:_judge@L269d3c1:mcdc, pgchangeling:replay@L284d0c0:mcdc, pgchangeling:replay@L284d0c1:mcdc, pgchangeling:cluster@L344d2c0:mcdc, pgchangeling:cluster@L344d2c1:mcdc, and 2 more. 36 unique-cause, 0 masking. Measured on the original only: no MC/DC tool for the port's language is wired in. Detail: qa/white/mcdc.json.

### loop

Bar: Each for and while loop in the ported functions runs 0, 1, 2 and many (3 or more) times on the original where feasible; an infeasible class is listed with a reason. Comprehensions are not counted as loops.
Tape: `shadow/qa/*.jsonl`. Side: original.

- 16 of 16 loop iteration classes reached (0, 1, 2, many). Most iterations seen in one entry: 4. Detail: qa/white/loop.json.

### dataflow

Bar: All-uses: every def-use pair of a local variable in the ported functions is exercised on the original, or listed with a reason (all-defs follows).
Tape: `shadow/qa/*.jsonl`. Side: original.

- 150 of 158 def-use pairs exercised (all-uses: c-uses, and p-uses per branch). Unreached, 0 without a reason: pgchangeling:replay:dead@L316->L298->L301, pgchangeling:replay:dead@L312->L298->L301, pgchangeling:replay:dead@L295->L298->L299, pgchangeling:replay:dead@L295->L299, pgchangeling:replay:line@L310->L322, pgchangeling:replay:line@L310->L320, pgchangeling:replay:line@L310->L315->L319, pgchangeling:replay:line@L310->L315->L316. All-defs: 34 of 35 definitions reach a use. Detail: qa/white/dataflow.json.

### mutation

Bar: the mutation score is reported and every surviving mutant is classified as equivalent or unreachable with a reason.
Tape: `shadow/qa/*.jsonl`. Side: port.

- 77 mutant(s): 69 killed, 8 survived, 0 unviable, 0 timed out; score 89.6%
- classified survivor src/pgchangeling/__init__.py:124 '+' -> '-': equivalent, The nesting depth only feeds a truth test (if depth:); 0 + 1 and 0 - 1 are both truthy and the depth is restored in finally, so outermost and nested calls are told apart as before.
- classified survivor src/pgchangeling/__init__.py:124 '1' -> '2': equivalent, The nesting depth only feeds a truth test (if depth:); 1 and 2 are both truthy and the depth is restored in finally, so outermost and nested calls are told apart as before.
- classified survivor src/pgchangeling/__init__.py:228 '1' -> '2': equivalent, bufsize only sets the pipes' buffering; replay() flushes after every request and reads whole lines, so no answer depends on it.
- classified survivor src/pgchangeling/__init__.py:228 '1' -> '0': equivalent, bufsize only sets the pipes' buffering; replay() flushes after every request and reads whole lines, so no answer depends on it.
- classified survivor src/pgchangeling/__init__.py:234 'or' -> 'and': equivalent, In the bool branch, two bools of the same type that are equal are the same object (True and False are singletons), so a is b and (a == b and type(a) is type(b)) are always both true or both false, and or and and agree.
- classified survivor src/pgchangeling/__init__.py:253 'True' -> 'False': equivalent, The lists' lengths are compared on the line before, so zip() over two lists of equal length gives the same pairs with or without strict.
- classified survivor src/pgchangeling/__init__.py:284 'and' -> 'or': equivalent, Adapter.start() opens both pipes, so both conditions of the assert are always true and and/or agree.
- classified survivor src/pgchangeling/__init__.py:293 'True' -> 'False': equivalent, The reader thread ends when the port's stdout closes, which the finally block makes sure of (it kills the port and waits for it), so whether the thread is a daemon changes no answer.

### static

Bar: Zero findings at the strict setting on the port, or each one suppressed with a reason; every tool ran.

- 0 open finding(s) of 54. Tools: ruff ruff 0.17.6, mypy mypy 2.4.1 (compiled: yes). Detail: qa/white/static.json.

### matrix

Bar: each function has at least the cases its risk level requires (low 10, medium 30, high 60), and every one of them matches.

- documented:close risk 3x3=9 high: needs 60, has 359, 359 match
- documented:judge risk 3x3=9 high: needs 60, has 276, 276 match
- documented:match_rate risk 1x3=3 medium: needs 30, has 229, 229 match
- documented:cluster risk 2x3=6 high: needs 60, has 230, 230 match
- documented:parse_tape risk 2x3=6 high: needs 60, has 279, 279 match
- documented:is_sensitive risk 2x3=6 high: needs 60, has 295, 295 match
- documented:replay risk 3x3=9 high: needs 60, has 271, 271 match
- documented:record risk 2x3=6 high: needs 60, has 251, 251 match
- documented:roundtrip risk 1x3=3 medium: needs 30, has 218, 218 match
- documented:scrubbed risk 2x3=6 high: needs 60, has 237, 237 match
- documented:wrap risk 1x3=3 medium: needs 30, has 240, 240 match

### regression

Bar: the impacted functions' calls replay first, then every tape replays, and every call matches.
Tape: `shadow/qa/*.jsonl`. Side: both.

- no release tag yet: every function counts as impacted
- impacted: documented:close, documented:judge, documented:match_rate, documented:cluster, documented:parse_tape, documented:is_sensitive, documented:replay, documented:record, documented:roundtrip, documented:scrubbed, documented:wrap
- impacted first: 2885 of 2885 call(s) match
- then everything: 2921 of 2921 call(s) on 11 tape(s) match

### pattern

Bar: every generated case runs on the original and the port gives the same answer.
Tape: `shadow/qa/pattern.jsonl`. Side: both.

- regex from CHANGELOG.md: '- Security checks: a dependency audit, a catastrophic-backtracking probe with 100 KB'
- float from CHANGELOG.md: '- Two whole numbers now compare exactly. Before, they went through the float tolerance, so'
- bigint from CHANGELOG.md: '`2**53 + 1` and `2**53` counted as a match.'
- unicode from CHANGELOG.md: '- Mirror: send the same HTTP requests to two or more local servers, normalize the noise,'

### oat

Bar: every generated case runs on the original, meets any outcome the spec states, and the port gives the same answer.
Tape: `shadow/qa/oat.jsonl`. Side: both.

- documented:close: L9, 9 runs for levels [3, 3]
- documented:judge: L9, 9 runs for levels [3, 3]
- documented:match_rate: no standard array fits 1 factor(s) with levels [3] (needs 2 to 15 factors of at most 3 levels)
- documented:cluster: no standard array fits 1 factor(s) with levels [3] (needs 2 to 15 factors of at most 3 levels)
- documented:parse_tape: no standard array fits 1 factor(s) with levels [3] (needs 2 to 15 factors of at most 3 levels)
- documented:is_sensitive: no standard array fits 1 factor(s) with levels [3] (needs 2 to 15 factors of at most 3 levels)
- documented:replay: L9, 9 runs for levels [3, 3]
- documented:record: L9, 9 runs for levels [3, 2]
- documented:roundtrip: no standard array fits 1 factor(s) with levels [2] (needs 2 to 15 factors of at most 3 levels)
- documented:scrubbed: L4, 4 runs for levels [2, 2, 2]
- documented:wrap: L9, 9 runs for levels [3, 3]

### artifact

Bar: the release artifact builds, installs in a fresh environment, and the installed copy passes every tape and README example.
Tape: `shadow/qa/*.jsonl`. Side: artifact.

- build: uv build --out-dir "{dist}" . -> exit 0
- install into a fresh environment -> exit 0
- prepare: cp "$QA_ROOT/qa/port/serve.py" "$QA_ROOT/qa/port/units.py" "$QA_ROOT/qa/port/toy.py" . -> exit 0
- tapes on the installed copy: 2921 of 2921 call(s) match
- README examples: 1 of 1 pass

### security

Bar: no known vulnerable dependency, no input taking over 1 s on a 100 KB adversarial string, no crash or hang on a 10 MB input within the time and memory limits, no secret or stray file in the package.

- pip-audit on 18 dependency(ies) -> exit 0
- documented:judge call at about 10 MB: answered in 1.8s, peak 177 MiB
- documented:match_rate oks at about 10 MB: answered in 4.8s, peak 253 MiB
- documented:cluster results at about 10 MB: answered in 0.8s, peak 78 MiB
- documented:parse_tape text at about 10 MB: answered in 0.2s, peak 78 MiB
- documented:is_sensitive name at about 10 MB: answered in 2.9s, peak 60 MiB
- documented:replay calls at about 10 MB: answered in 0.7s, peak 91 MiB
- documented:replay lines at about 10 MB: answered in 0.5s, peak 77 MiB
- documented:record steps at about 10 MB: answered in 0.6s, peak 78 MiB
- documented:roundtrip calls at about 10 MB: answered in 0.9s, peak 77 MiB
- documented:scrubbed host at about 10 MB: answered in 1.8s, peak 176 MiB
- documented:scrubbed extra at about 10 MB: answered in 3.9s, peak 269 MiB
- documented:scrubbed keep at about 10 MB: answered in 0.5s, peak 100 MiB
- documented:wrap argv at about 10 MB: answered in 1.7s, peak 137 MiB
- backtracking probe: 16 of 16 adversarial 100 KB input(s) answered within 1s
- scanned pgchangeling-0.3.0-py3-none-any.whl and pgchangeling-0.3.0.tar.gz: no secrets or stray files

## Tools

- coverage: 7.18.0
- coverage.py: coverage.py --branch
- git: git version 2.50.1 (Apple Git-155)
- mypy: mypy 2.4.1 (compiled: yes)
- pgchangeling: 0.3.0
- pip-audit: 2.9.0
- pydantic: 2.14.4
- python: 3.11.4
- ruff: ruff 0.17.6
- uv: uv 0.13.6 (329bf9448 2026-10-26 aarch64-apple-darwin)
