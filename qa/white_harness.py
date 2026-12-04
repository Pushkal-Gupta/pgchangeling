"""White-box measurement of pgchangeling's replay and compare functions, with the qa engine.

    QA_ROOT=$PWD uv run python qa/white_harness.py

The engine's white-box runner (pgchangeling.qa.white) measures the functions named as
targets while it replays the tapes, and expects each tape to call those functions directly.
Here the tapes call the oracle (documented:<name>, qa/oracle/documented.py), and the real
functions are reached through qa/port/units.py. So the replay is replaced, and only it:
every call of every tape (shadow/qa/*.jsonl) runs through units.py, under coverage.py and
then under the engine's instrumenter, and its answer must equal the oracle's recorded one
(compared with the oracle's own close(), so that pgchangeling._close, one of the measured
functions, is not run by the comparison itself). Everything else (the CFG, basis paths,
conditions, MC/DC, loops, def-use pairs, static analysis, the report entries) is the
engine's.

The measured functions are pgchangeling._close, _judge, replay, match_rate, cluster and
load_tape, and pgchangeling.runner.is_sensitive. The results replace the white-box entries
in qa/report.json (statement, branch, path, condition, mcc, mcdc, loop, dataflow, static);
the other entries are kept.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "qa" / "port"), str(ROOT / "qa" / "oracle")]

import documented  # noqa: E402
import units  # noqa: E402

from pgchangeling.qa import cli as qa_cli  # noqa: E402
from pgchangeling.qa import white  # noqa: E402
from pgchangeling.qa.model import QAContext  # noqa: E402
from pgchangeling.qa.spec import load_spec  # noqa: E402

TARGETS = ["pgchangeling:_close", "pgchangeling:_judge", "pgchangeling:replay",
           "pgchangeling:match_rate", "pgchangeling:cluster", "pgchangeling:load_tape",
           "pgchangeling.runner:is_sensitive"]


def tape_files() -> list[Path]:
    return sorted((ROOT / "shadow" / "qa").glob("*.jsonl"))


def replay(_targets: Any, _tapes: Any) -> white.Replay:
    """Every call of every tape through units.py, checked against what was recorded."""
    out = white.Replay()
    units.session_reset()
    for tape in tape_files():
        for line in tape.read_text(encoding="utf-8").split("\n"):
            if not line.strip():
                continue
            call = json.loads(line)
            out.calls += 1
            fn = getattr(units, call["fn"].partition(":")[2])
            try:
                got, err = json.loads(json.dumps(fn(*call.get("args", []),
                                                    **call.get("kwargs", {})))), None
            except Exception as exc:  # noqa: BLE001 - every exception is an answer
                got, err = None, type(exc).__name__
            want_err = call.get("error")
            if err == want_err and (err is not None or
                                    documented.close(call.get("result"), got) is None):
                out.reproduced += 1
            elif len(out.differ) < 20:
                out.differ.append(f"{tape.name}: {call['fn']}")
    return out


def main() -> int:
    spec = load_spec(ROOT / "qa" / "spec.toml")
    cfg = {"targets": TARGETS, "original_path": [], "language": "python",
           "port_cmd": list(spec.package.port_cmd), **spec.white}
    cfg["port_dir"] = spec.white.get("port_dir", "src/pgchangeling")
    white.replay_original = replay
    white._tapes = lambda ctx: tape_files()  # noqa: SLF001
    ctx = QAContext(root=ROOT, port_cmd=[sys.executable, str(ROOT / "qa" / "port" / "serve.py")])
    results = white.run(cfg, ctx)
    old = qa_cli.load_report(ctx.qa_dir)
    merged = qa_cli.merge(old, results)
    tools = dict(old.tools) if old else {}
    tools.update(ctx.tools)
    qa_cli.write_report(ctx.qa_dir, qa_cli.build_report(spec, merged, tools))
    for r in results:
        state = "n/a" if not r.applies else "ok" if r.ok else "FAIL"
        print(f"{r.id:<11} {state:<5} {r.metric.name}: {r.metric.hit} of {r.metric.total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
