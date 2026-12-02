"""Fake OpenAI-compatible completion servers for the Mirror tests, served through
httpx.MockTransport.

Two implementations of the same API, one in Python and one in Rust, that differ like this:

* Python rejects ``max_tokens`` above the model length with a 400 and a ``BadRequestError``;
  the Rust one accepts the request and clamps the value.
* Rust sends an extra empty chunk in a stream.
* ids, ``created``, ``system_fingerprint``, usage timings and error wording differ on every
  side and must not be reported.
"""

from __future__ import annotations

import itertools
import json
from typing import Any

import httpx

MAX_MODEL_LEN = 512
PY = "http://127.0.0.1:8001"
RUST = "http://127.0.0.1:8002"
CANDIDATE = "http://localhost:8003"

_counter = itertools.count(1000)


def _error(message: str, param: str) -> httpx.Response:
    body = {"error": {"message": message, "type": "BadRequestError", "param": param, "code": 400}}
    return httpx.Response(400, json=body)


def _sse(chunks: list[dict[str, Any]]) -> httpx.Response:
    lines = [f"data: {json.dumps(c)}\n\n" for c in chunks] + ["data: [DONE]\n\n"]
    return httpx.Response(
        200, content="".join(lines).encode(), headers={"content-type": "text/event-stream"}
    )


def make_server(
    flavour: str,
    *,
    caps_max_tokens: bool,
    extra_empty_chunk: bool,
    finish_reason: str = "length",
    text: str = "Hello world",
) -> httpx.MockTransport:
    """Build one fake frontend. ``flavour`` only changes ids, wording and timings."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        n = next(_counter)
        max_tokens = body.get("max_tokens", 16)
        if max_tokens < 0:
            wording = {"python": "max_tokens must be at least 1, got -1."}.get(
                flavour, "invalid value for max_tokens: must be positive"
            )
            return _error(wording, "max_tokens")
        if caps_max_tokens and max_tokens > MAX_MODEL_LEN:
            return _error(
                f"{flavour}: max_tokens={max_tokens} exceeds max_model_len {MAX_MODEL_LEN}",
                "max_tokens",
            )
        common = {"id": f"cmpl-{flavour}-{n}", "created": 1700000000 + n, "model": body["model"]}
        if body.get("stream"):
            words = [text[: len(text) // 2], text[len(text) // 2 :]]
            chunks: list[dict[str, Any]] = [
                {**common, "object": "text_completion",
                 "choices": [{"index": 0, "text": w, "finish_reason": None}]}
                for w in words
            ]
            if extra_empty_chunk:
                chunks.append({**common, "object": "text_completion",
                               "choices": [{"index": 0, "text": "", "finish_reason": None}]})
            chunks.append({**common, "object": "text_completion",
                           "choices": [{"index": 0, "text": "", "finish_reason": finish_reason}]})
            return _sse(chunks)
        usage: dict[str, Any] = {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4}
        if flavour != "python":
            usage["prompt_time_ms"] = 0.123456 * n
        return httpx.Response(
            200,
            json={
                **common,
                "object": "text_completion",
                "system_fingerprint": f"fp-{flavour}-{n}",
                "choices": [{"index": 0, "text": text, "finish_reason": finish_reason,
                             "logprobs": None, "score": 0.123456789}],
                "usage": usage,
            },
        )

    return httpx.MockTransport(handler)


def route(servers: dict[str, httpx.MockTransport]) -> httpx.MockTransport:
    """One transport that dispatches on scheme://host:port to the matching fake server."""

    def handler(request: httpx.Request) -> httpx.Response:
        origin = f"{request.url.scheme}://{request.url.host}:{request.url.port}"
        server = servers.get(origin)
        if server is None:
            raise httpx.ConnectError("connection refused", request=request)
        return server.handle_request(request)

    return httpx.MockTransport(handler)


def python_server() -> httpx.MockTransport:
    return make_server("python", caps_max_tokens=True, extra_empty_chunk=False)


def rust_main_server() -> httpx.MockTransport:
    return make_server("rust", caps_max_tokens=False, extra_empty_chunk=True)


def rust_fixed_server() -> httpx.MockTransport:
    return make_server("rustpr", caps_max_tokens=True, extra_empty_chunk=True)


CASES_TOML = """
[defaults]
path = "/v1/completions"
tags = ["completions"]

[defaults.json]
model = "{model}"
prompt = "Hello"
temperature = 0

[[case]]
name = "basic"
json = { max_tokens = 2 }

[[case]]
name = "stream-basic"
stream = true
json = { max_tokens = 2, stream = true }

[[case]]
name = "negative-max-tokens"
json = { max_tokens = -1 }
expect = { status = 400, error_type = "BadRequestError" }

[[sweep]]
name = "max-tokens"
param = "max_tokens"
values = [16, 513]
json = { prompt = "Hi" }
normalize = ["choices[*].logprobs"]
"""
