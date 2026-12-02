"""Markdown reports for a Mirror run or a baseline-vs-candidate delta.

The layout is before-after evidence: for each case the request, each side's status and
normalized output, then the discrepancies. Every value taken from a response is put inside
a code span or a fenced block as ASCII-only JSON, so response text cannot break a table.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from shapeshifter.mirror.compare import normalized_view
from shapeshifter.mirror.models import CaseResult, Discrepancy, MirrorDelta, MirrorRun

EXCERPT_LINES = 40


def _code(value: object) -> str:
    text = str(value).replace("`", "'").replace("|", "\\|").replace("\n", " ").replace("\r", " ")
    return f"`{text}`" if text else "` `"


def _json_block(obj: Any) -> list[str]:
    lines = json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=True, default=str).split("\n")
    if len(lines) > EXCERPT_LINES:
        more = len(lines) - EXCERPT_LINES
        lines = [*lines[:EXCERPT_LINES], f"... {more} more lines"]
    return ["```json", *lines, "```"]


def _when(dt: datetime) -> str:
    return f"{dt:%Y-%m-%d %H:%M:%S} UTC"


def _status(result: CaseResult, side: str) -> str:
    o = result.outcomes.get(side)
    if o is None:
        return "-"
    return _code("error" if o.error is not None else o.status)


def _table(rows: list[Discrepancy], with_case: bool) -> list[str]:
    head = ["Class", "Side", "Path", "Reference", "Other", "Correctness"]
    if with_case:
        head.insert(0, "Case")
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for d in rows:
        cells = [_code(d.kind.value), _code(d.side), _code(d.path),
                 _code(f"{d.reference}: {d.reference_value}"), _code(d.other_value),
                 "yes" if d.correctness else "no"]
        if with_case:
            cells.insert(0, _code(d.case))
        lines.append("| " + " | ".join(cells) + " |")
    return lines


def _render_case(result: CaseResult, run: MirrorRun) -> list[str]:
    case = result.case
    lines = [f"## Case {_code(case.name)}", ""]
    meta = f"{_code(case.method + ' ' + case.path)}, stream: {'yes' if case.stream else 'no'}"
    if case.tags:
        meta += ", tags: " + ", ".join(_code(t) for t in case.tags)
    lines += [meta + ".", ""]
    if case.expect is not None:
        exp = []
        if case.expect.status is not None:
            exp.append(f"status {_code(case.expect.status)}")
        if case.expect.error_type is not None:
            exp.append(f"error type {_code(case.expect.error_type)}")
        if exp:
            lines += ["Expected by the spec: " + ", ".join(exp) + ".", ""]
    lines += ["Request body:", "", *_json_block(result.request_body), ""]
    lines += ["| Side | Status | Content type | Time (ms) |", "|---|---|---|---|"]
    for side in run.sides:
        o = result.outcomes.get(side)
        if o is None:
            continue
        lines.append(f"| {_code(side)} | {_status(result, side)} | "
                     f"{_code(o.content_type or '-')} | {o.elapsed_ms:.1f} |")
    lines.append("")
    views = {side: normalized_view(case, o)[0] for side, o in result.outcomes.items()}
    distinct = {json.dumps(v, sort_keys=True, default=str) for v in views.values()}
    if len(distinct) == 1 and len(views) > 1:
        lines += ["Normalized output, the same on every side:", "",
                  *_json_block(next(iter(views.values()))), ""]
    else:
        for side, view in views.items():
            lines += [f"Normalized output of {_code(side)}:", "", *_json_block(view), ""]
    if result.rules_applied:
        lines += ["Normalization applied: " + ", ".join(_code(r) for r in result.rules_applied)
                  + ".", ""]
    if result.discrepancies:
        lines += ["Discrepancies:", "", *_table(result.discrepancies, with_case=False), ""]
    else:
        lines += ["No discrepancies.", ""]
    return lines


def _render_run(run: MirrorRun) -> str:
    found = run.discrepancies
    correct = sum(d.correctness for d in found)
    with_diffs = sum(bool(r.discrepancies) for r in run.results)
    lines = [
        f"# Mirror run {_code(run.id)}",
        "",
        f"Model {_code(run.model)}, mode {_code(run.mode)}, reference side "
        f"{_code(run.reference)}. Started {_when(run.started_at)}, finished "
        f"{_when(run.finished_at)}.",
        "",
        "| Side | Base URL |",
        "|---|---|",
        *[f"| {_code(name)} | {_code(url)} |" for name, url in run.sides.items()],
        "",
        "## Summary",
        "",
        f"{len(run.results)} cases, {with_diffs} with discrepancies. {len(found)} "
        f"discrepancies, {correct} of them correctness.",
        "",
        "| Case | " + " | ".join(_code(s) for s in run.sides) + " | Discrepancies |",
        "|" + "---|" * (len(run.sides) + 2),
    ]
    for r in run.results:
        statuses = " | ".join(_status(r, s) for s in run.sides)
        lines.append(f"| {_code(r.case.name)} | {statuses} | {len(r.discrepancies)} |")
    lines.append("")
    if found:
        lines += ["All discrepancies:", "", *_table(found, with_case=True), ""]
    for r in run.results:
        lines += _render_case(r, run)
    return "\n".join(lines).rstrip("\n") + "\n"


def _render_delta(delta: MirrorDelta) -> str:
    lines = [
        "# Mirror delta",
        "",
        f"Baseline run {_code(delta.baseline_id)}, candidate run {_code(delta.candidate_id)}.",
        "",
        f"Verdict: {delta.verdict.value}.",
        "",
        *[f"- {r}" for r in delta.reasons],
        "",
    ]
    for title, rows in (("Fixed", delta.fixed), ("Introduced", delta.introduced),
                        ("Unchanged", delta.unchanged)):
        lines += [f"## {title} ({len(rows)})", ""]
        lines += [*_table(rows, with_case=True), ""] if rows else ["None.", ""]
    return "\n".join(lines).rstrip("\n") + "\n"


def render_markdown(obj: MirrorRun | MirrorDelta) -> str:
    """Render a run or a delta as Markdown."""
    if isinstance(obj, MirrorDelta):
        return _render_delta(obj)
    return _render_run(obj)
