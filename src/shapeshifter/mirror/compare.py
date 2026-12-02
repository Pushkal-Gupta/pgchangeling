"""Compare normalized outcomes across sides, and a baseline run against a candidate run."""

from __future__ import annotations

import json
import re
from typing import Any

from shapeshifter.mirror.cases import MirrorCase
from shapeshifter.mirror.models import (
    DiffKind,
    Discrepancy,
    MirrorDelta,
    MirrorRun,
    Outcome,
)
from shapeshifter.mirror.normalize import Normalizer

ABSENT = "<absent>"
REPR_LIMIT = 80

# Top-level fields a client needs: one side missing them is a correctness discrepancy.
REQUIRED_TOP = frozenset({"id", "object", "created", "model", "choices", "usage", "error"})
CORRECT_VALUE = re.compile(
    r"^choices\[\d+\]\.(text|finish_reason|token_ids|prompt_token_ids|message\.content"
    r"|message\.tool_calls\b.*|delta\.content)$"
    r"|^error\.(type|code)$"
)
CORRECT_SCHEMA = re.compile(r"^choices\[\d+\]$")
STREAM_PREFIX = "stream."


def short_repr(value: Any) -> str:
    """A one-line JSON repr, truncated. ASCII only, so it is safe in any report."""
    if value is _MISSING:
        return ABSENT
    text = json.dumps(value, sort_keys=True, ensure_ascii=True, default=str)
    return text if len(text) <= REPR_LIMIT else text[: REPR_LIMIT - 3] + "..."


class _Missing:
    pass


_MISSING: Any = _Missing()


def _mime(content_type: str | None) -> str | None:
    if content_type is None:
        return None
    return content_type.split(";", 1)[0].strip().lower() or None


def chunk_kind(chunk: Any) -> str:
    """Classify a normalized stream chunk: content, finish, role, usage, error or empty."""
    if not isinstance(chunk, dict):
        return "raw"
    if "error" in chunk:
        return "error"
    if "_raw" in chunk:
        return "raw"
    choices = chunk.get("choices") or []
    usage = " +usage" if chunk.get("usage") else ""
    if not choices:
        return "usage" if usage else "empty"
    content = finish = role = False
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        raw_delta = choice.get("delta")
        delta: dict[str, Any] = raw_delta if isinstance(raw_delta, dict) else {}
        if choice.get("text") or delta.get("content") or delta.get("tool_calls") or delta.get(
            "reasoning_content"
        ):
            content = True
        if choice.get("finish_reason") is not None:
            finish = True
        if delta.get("role"):
            role = True
    if content and finish:
        kind = "content+finish"
    elif finish:
        kind = "finish"
    elif content:
        kind = "content"
    elif role:
        kind = "role"
    else:
        kind = "empty"
    return kind + usage


def _collapse(kinds: list[str]) -> list[str]:
    """Merge runs of content chunks: chunk boundaries inside the text are not compared."""
    out: list[str] = []
    for k in kinds:
        if k == "content" and out and out[-1] == "content":
            continue
        out.append(k)
    return out


def _key_paths(obj: Any, path: str = "") -> set[str]:
    out: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            sub = f"{path}.{k}" if path else k
            out.add(sub)
            out |= _key_paths(v, sub)
    elif isinstance(obj, list):
        for v in obj:
            out |= _key_paths(v, f"{path}[*]")
    return out


def normalized_view(case: MirrorCase, outcome: Outcome) -> tuple[dict[str, Any], list[str]]:
    """The comparable form of an outcome, and the normalization rules that fired."""
    norm = Normalizer(case.normalize, exact_error_message=case.exact_error_message)
    view: dict[str, Any] = {"status": outcome.status, "content_type": _mime(outcome.content_type)}
    if outcome.error is not None:
        view["error"] = outcome.error
    if outcome.chunks is not None:
        chunks = [norm(c) for c in outcome.chunks]
        aggregate = norm(dict(outcome.aggregate or {}))
        aggregate.pop("chunk_count", None)
        keys: set[str] = set()
        for c in chunks:
            keys |= _key_paths(c)
        view["stream"] = {
            "aggregate": aggregate,
            "kinds": _collapse([chunk_kind(c) for c in chunks]),
            "chunk_keys": sorted(keys),
        }
    elif outcome.body is not None:
        view["body"] = norm(outcome.body)
    elif outcome.text is not None:
        view["text"] = outcome.text
    return view, norm.rules


class _Collector:
    def __init__(self, case: str, side: str, reference: str) -> None:
        self.case, self.side, self.reference = case, side, reference
        self.found: list[Discrepancy] = []

    def add(self, kind: DiffKind, path: str, ref: Any, other: Any, correctness: bool) -> None:
        self.found.append(Discrepancy(
            case=self.case, kind=kind, path=path, side=self.side, reference=self.reference,
            reference_value=short_repr(ref), other_value=short_repr(other),
            correctness=correctness,
        ))


def _is_correctness(kind: DiffKind, path: str) -> bool:
    streamed = path.startswith(STREAM_PREFIX)
    bare = path[len(STREAM_PREFIX):] if streamed else path
    if kind in (DiffKind.VALUE, DiffKind.STREAM):
        return bool(CORRECT_VALUE.match(bare))
    if kind is DiffKind.SCHEMA:
        # A stream aggregate has no required top level of its own; only lost choices count.
        return (not streamed and bare in REQUIRED_TOP) or bool(CORRECT_SCHEMA.match(bare))
    return kind in (DiffKind.STATUS, DiffKind.ERROR, DiffKind.EXPECT)


def _join(path: str, key: str) -> str:
    return f"{path}.{key}" if path else key


def _diff(a: Any, b: Any, path: str, out: _Collector, kind: DiffKind | None = None) -> None:
    """Deep diff. ``kind`` forces one class (STREAM for stream aggregates)."""
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b)):
            sub = _join(path, key)
            if key not in a or key not in b:
                k = kind or DiffKind.SCHEMA
                out.add(k, sub, a.get(key, _MISSING), b.get(key, _MISSING),
                        _is_correctness(DiffKind.SCHEMA, sub))
            else:
                _diff(a[key], b[key], sub, out, kind)
        return
    if isinstance(a, list) and isinstance(b, list):
        for i in range(max(len(a), len(b))):
            sub = f"{path}[{i}]"
            if i >= len(a) or i >= len(b):
                k = kind or DiffKind.SCHEMA
                out.add(k, sub, a[i] if i < len(a) else _MISSING,
                        b[i] if i < len(b) else _MISSING, _is_correctness(DiffKind.SCHEMA, sub))
            else:
                _diff(a[i], b[i], sub, out, kind)
        return
    if type(a) is not type(b) or a != b:
        k = kind or DiffKind.VALUE
        out.add(k, path or "$", a, b, _is_correctness(DiffKind.VALUE, path))


def _compare_pair(ref: dict[str, Any], other: dict[str, Any], out: _Collector) -> None:
    if ("error" in ref) != ("error" in other):
        out.add(DiffKind.ERROR, "connection", ref.get("error", ref["status"]),
                other.get("error", other["status"]), True)
        return
    if "error" in ref:
        return  # both sides failed to answer: nothing to compare between them
    if ref["status"] != other["status"]:
        out.add(DiffKind.STATUS, "status", ref["status"], other["status"], True)
        return
    if ref["content_type"] != other["content_type"]:
        out.add(DiffKind.VALUE, "headers.content-type", ref["content_type"],
                other["content_type"], False)
    shapes = {name for name in ("stream", "body", "text") if name in ref}
    other_shapes = {name for name in ("stream", "body", "text") if name in other}
    if shapes != other_shapes:
        kind = DiffKind.STREAM if "stream" in shapes | other_shapes else DiffKind.SCHEMA
        out.add(kind, "stream" if kind is DiffKind.STREAM else "body",
                sorted(shapes) or None, sorted(other_shapes) or None, True)
        return
    if "stream" in ref:
        rs, os_ = ref["stream"], other["stream"]
        _diff(rs["aggregate"], os_["aggregate"], "stream", out, DiffKind.STREAM)
        if rs["kinds"] != os_["kinds"]:
            out.add(DiffKind.STREAM, "stream.chunks", rs["kinds"], os_["kinds"], False)
        if rs["chunk_keys"] != os_["chunk_keys"]:
            only_ref = sorted(set(rs["chunk_keys"]) - set(os_["chunk_keys"]))
            only_other = sorted(set(os_["chunk_keys"]) - set(rs["chunk_keys"]))
            out.add(DiffKind.STREAM, "stream.chunk_keys", only_ref, only_other, False)
    elif "body" in ref:
        _diff(ref["body"], other["body"], "", out)
    elif "text" in ref and ref["text"] != other["text"]:
        out.add(DiffKind.VALUE, "text", ref["text"], other["text"], False)


def _error_type(view: dict[str, Any]) -> Any:
    body = view.get("body")
    if not isinstance(body, dict):
        return _MISSING
    err = body.get("error")
    if isinstance(err, dict):
        return err.get("type", _MISSING)
    if body.get("object") == "error":
        return body.get("type", _MISSING)
    return _MISSING


def _check_expect(case: MirrorCase, side: str, view: dict[str, Any]) -> list[Discrepancy]:
    if case.expect is None:
        return []
    out = _Collector(case.name, side, "expect")
    exp = case.expect
    if exp.status is not None and view["status"] != exp.status:
        got = view["status"] if "error" not in view else view["error"]
        out.add(DiffKind.EXPECT, "status", exp.status, got, True)
    if exp.error_type is not None and not out.found:  # a wrong status already says it
        got = _error_type(view)
        if got != exp.error_type:
            out.add(DiffKind.EXPECT, "error.type", exp.error_type, got, True)
    if exp.text_excludes:
        doc = view.get("body")
        if doc is None:
            doc = (view.get("stream") or {}).get("aggregate")
        for path, text in _generated_texts(doc):
            for needle in exp.text_excludes:
                if needle in text:
                    out.add(DiffKind.EXPECT, path, f"text without {needle!r}", text, True)
    return out.found


def _generated_texts(doc: Any) -> list[tuple[str, str]]:
    """(path, text) for every generated text in a completions, chat or responses body."""
    found: list[tuple[str, str]] = []
    if not isinstance(doc, dict):
        return found
    for i, choice in enumerate(doc.get("choices") or []):
        if not isinstance(choice, dict):
            continue
        if isinstance(choice.get("text"), str):
            found.append((f"choices[{i}].text", choice["text"]))
        msg = choice.get("message") or choice.get("delta") or {}
        if isinstance(msg, dict) and isinstance(msg.get("content"), str):
            found.append((f"choices[{i}].message.content", msg["content"]))
    for i, item in enumerate(doc.get("output") or []):
        parts = item.get("content") if isinstance(item, dict) else None
        for j, part in enumerate(parts or []):
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                found.append((f"output[{i}].content[{j}].text", part["text"]))
    return found


def compare_case(
    case: MirrorCase, outcomes: dict[str, Outcome], reference: str
) -> list[Discrepancy]:
    """Compare every side with the reference side, then each side with the expectation."""
    views = {name: normalized_view(case, o)[0] for name, o in outcomes.items()}
    found: list[Discrepancy] = []
    for name, view in views.items():
        if name == reference:
            continue
        out = _Collector(case.name, name, reference)
        _compare_pair(views[reference], view, out)
        found.extend(out.found)
    for name, view in views.items():
        found.extend(_check_expect(case, name, view))
    return found


def case_rules(case: MirrorCase, outcomes: dict[str, Outcome]) -> list[str]:
    rules: set[str] = set()
    for o in outcomes.values():
        rules.update(normalized_view(case, o)[1])
    return sorted(rules)


def _keyer(run: MirrorRun) -> Any:
    position = {name: i for i, name in enumerate(run.sides)}

    def key(d: Discrepancy) -> tuple[str, str, str, int, bool]:
        # Sides are matched by position, not name: the candidate side is usually renamed.
        return (d.case, d.kind.value, d.path, position.get(d.side, -1), d.reference == "expect")

    return key


def compare_runs(baseline: MirrorRun, candidate: MirrorRun) -> MirrorDelta:
    """Which discrepancies the candidate fixed, introduced or left in place."""
    bkey, ckey = _keyer(baseline), _keyer(candidate)
    base = {bkey(d): d for d in baseline.discrepancies}
    cand = {ckey(d): d for d in candidate.discrepancies}
    return MirrorDelta(
        baseline_id=baseline.id,
        candidate_id=candidate.id,
        fixed=[d for k, d in base.items() if k not in cand],
        introduced=[d for k, d in cand.items() if k not in base],
        unchanged=[d for k, d in cand.items() if k in base],
    )
