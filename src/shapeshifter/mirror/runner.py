"""Send every case to every side and record what came back.

Requests go only to local servers (``http://127.0.0.1`` or ``http://localhost``): the sides
are servers you started (or `ServerPool` started), never a remote API. A network error is
recorded as an outcome of the case, not raised.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from shapeshifter.mirror.cases import MirrorCase, load_cases
from shapeshifter.mirror.compare import case_rules, compare_case
from shapeshifter.mirror.models import CaseResult, MirrorRun, Outcome
from shapeshifter.mirror.render import render_markdown

LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost"})
MAX_TEXT = 20_000
DEFAULT_TIMEOUT = 30.0


class UnsafeTargetError(ValueError):
    """A side's base URL is not a local plain-HTTP server."""


def check_local_url(url: str) -> str:
    """Return ``url`` without a trailing slash if it is http://127.0.0.1 or localhost.

    Anything else (another host, https, credentials, a query or fragment) raises
    UnsafeTargetError.
    """
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise UnsafeTargetError(f"not a valid URL: {url!r}") from exc
    if parts.scheme != "http":
        raise UnsafeTargetError(f"only http:// to a local server is allowed: {url!r}")
    if parts.hostname not in LOCAL_HOSTS:
        raise UnsafeTargetError(f"host must be 127.0.0.1 or localhost: {url!r}")
    if parts.username is not None or parts.password is not None:
        raise UnsafeTargetError(f"credentials in the URL are not allowed: {url!r}")
    if parts.query or parts.fragment:
        raise UnsafeTargetError(f"query and fragment are not allowed: {url!r}")
    netloc = parts.hostname if port is None else f"{parts.hostname}:{port}"
    return f"http://{netloc}{parts.path.rstrip('/')}"


def parse_sse(text: str) -> tuple[list[Any], dict[str, Any]]:
    """Parse server-sent events into the ``data:`` chunks and an aggregate.

    The aggregate concatenates ``choices[i].text`` and ``choices[i].delta.content`` per
    choice index, keeps the last non-null ``finish_reason`` per choice and the last
    non-null ``usage``, and records whether ``[DONE]`` arrived. A chunk that is not JSON is
    kept as ``{"_raw": "<payload>"}``.
    """
    chunks: list[Any] = []
    done = False
    texts: dict[int, list[str]] = {}
    finish: dict[int, Any] = {}
    usage: Any = None
    error: Any = None
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            done = True
            continue
        try:
            chunk = json.loads(payload)
        except ValueError:
            chunks.append({"_raw": payload})
            continue
        chunks.append(chunk)
        if not isinstance(chunk, dict):
            continue
        if chunk.get("usage") is not None:
            usage = chunk["usage"]
        if chunk.get("error") is not None:
            error = chunk["error"]
        for choice in chunk.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            idx = choice.get("index", 0)
            if not isinstance(idx, int):
                continue
            parts = texts.setdefault(idx, [])
            if isinstance(choice.get("text"), str):
                parts.append(choice["text"])
            delta = choice.get("delta")
            if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                parts.append(delta["content"])
            if choice.get("finish_reason") is not None:
                finish[idx] = choice["finish_reason"]
    aggregate: dict[str, Any] = {
        "choices": [
            {"index": i, "text": "".join(texts[i]), "finish_reason": finish.get(i)}
            for i in sorted(texts)
        ],
        "usage": usage,
        "done": done,
        "chunk_count": len(chunks),
    }
    if error is not None:
        aggregate["error"] = error
    return chunks, aggregate


def _send(client: httpx.Client, side: str, base: str, case: MirrorCase,
          body: dict[str, Any]) -> Outcome:
    url = base + case.path
    start = time.perf_counter()
    try:
        # Local servers only: check_local_url ran on every base before this point.
        resp = client.request(case.method, url, json=None if case.method == "GET" else body)
        raw = resp.content
    except httpx.HTTPError as exc:
        return Outcome(side=side, error=f"{type(exc).__name__}: {exc}",
                       elapsed_ms=(time.perf_counter() - start) * 1000)
    elapsed = (time.perf_counter() - start) * 1000
    content_type = resp.headers.get("content-type")
    text = resp.text
    out = Outcome(side=side, status=resp.status_code, content_type=content_type,
                  elapsed_ms=elapsed, raw_sha256=hashlib.sha256(raw).hexdigest())
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    if case.stream and (mime == "text/event-stream" or text.lstrip().startswith("data:")):
        out.chunks, out.aggregate = parse_sse(text)
        return out
    try:
        out.body = json.loads(text)
    except ValueError:
        out.text = text[:MAX_TEXT]
    if out.body is None and out.text is None:
        out.text = text[:MAX_TEXT]
    return out


def run_cases(
    cases: list[MirrorCase],
    sides: dict[str, str],
    model: str,
    timeout: float = DEFAULT_TIMEOUT,
    *,
    transport: httpx.BaseTransport | None = None,
) -> MirrorRun:
    """Run every case on every side. The first side in ``sides`` is the reference.

    All base URLs are checked with :func:`check_local_url` before any request is sent.
    ``transport`` is for tests (httpx.MockTransport).
    """
    if not sides:
        raise ValueError("need at least one side")
    bases = {name: check_local_url(url) for name, url in sides.items()}
    reference = next(iter(bases))
    started = datetime.now(UTC)
    results: list[CaseResult] = []
    with httpx.Client(timeout=timeout, transport=transport, trust_env=False,
                      follow_redirects=False) as client:
        for case in cases:
            body = case.render_body(model)
            outcomes = {name: _send(client, name, base, case, body)
                        for name, base in bases.items()}
            results.append(CaseResult(
                case=case, request_body=body, outcomes=outcomes,
                discrepancies=compare_case(case, outcomes, reference),
                rules_applied=case_rules(case, outcomes),
            ))
    finished = datetime.now(UTC)
    return MirrorRun(
        id=f"mirror-{started:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}",
        model=model, sides=bases, reference=reference, started_at=started,
        finished_at=finished, results=results,
    )


def run_to_json(run: MirrorRun) -> str:
    return run.model_dump_json(indent=2) + "\n"


def load_run(path: str | Path) -> MirrorRun:
    return MirrorRun.model_validate_json(Path(path).read_text(encoding="utf-8"))


def mirror_main(
    cases_path: str | Path,
    sides: dict[str, str],
    model: str,
    out_dir: str | Path,
    timeout: float = DEFAULT_TIMEOUT,
    *,
    transport: httpx.BaseTransport | None = None,
) -> MirrorRun:
    """Load cases, run them on every side, write ``out_dir/run.json`` and ``report.md``."""
    run = run_cases(load_cases(cases_path), sides, model, timeout, transport=transport)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "run.json").write_text(run_to_json(run), encoding="utf-8")
    (out / "report.md").write_text(render_markdown(run), encoding="utf-8")
    return run
