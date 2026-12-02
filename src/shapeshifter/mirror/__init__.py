"""Mirror: differential runs of one HTTP API across two or more local servers.

Typical use::

    run = mirror_main("cases.toml", {"python": "http://127.0.0.1:8001",
                                     "rust": "http://127.0.0.1:8002"}, "my-model", "out/")
    delta = compare_runs(load_run("base/run.json"), run)
"""

from __future__ import annotations

from shapeshifter.mirror.cases import Expectation, MirrorCase, load_cases, parse_cases
from shapeshifter.mirror.compare import compare_case, compare_runs
from shapeshifter.mirror.models import (
    CaseResult,
    DiffKind,
    Discrepancy,
    MirrorDelta,
    MirrorRun,
    Outcome,
    Verdict,
    verdict_for,
)
from shapeshifter.mirror.normalize import normalize_json, parse_path
from shapeshifter.mirror.render import render_markdown
from shapeshifter.mirror.runner import (
    UnsafeTargetError,
    check_local_url,
    load_run,
    mirror_main,
    parse_sse,
    run_cases,
    run_to_json,
)

__all__ = [
    "CaseResult",
    "DiffKind",
    "Discrepancy",
    "Expectation",
    "MirrorCase",
    "MirrorDelta",
    "MirrorRun",
    "Outcome",
    "UnsafeTargetError",
    "Verdict",
    "check_local_url",
    "compare_case",
    "compare_runs",
    "load_cases",
    "load_run",
    "mirror_main",
    "normalize_json",
    "parse_cases",
    "parse_path",
    "parse_sse",
    "render_markdown",
    "run_cases",
    "run_to_json",
    "verdict_for",
]
