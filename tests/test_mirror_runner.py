import httpx
import pytest
from _mirror_fakes import (
    CASES_TOML,
    PY,
    RUST,
    python_server,
    route,
    rust_main_server,
)

from shapeshifter.mirror import (
    DiffKind,
    MirrorCase,
    UnsafeTargetError,
    check_local_url,
    parse_cases,
    parse_sse,
    run_cases,
)

SIDES = {"python": PY, "rust": RUST}


def _parity_run():  # type: ignore[no-untyped-def]
    transport = route({PY: python_server(), RUST: rust_main_server()})
    return run_cases(parse_cases(CASES_TOML), SIDES, "tiny-model", transport=transport)


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:8001",
        "http://10.0.0.5:8001",
        "http://localhost.evil.example:8001",
        "http://user@127.0.0.1:8001",
        "http://127.0.0.1:8001/?next=http://evil.example",
        "http://example.com",
        "file:///etc/passwd",
        "127.0.0.1:8001",
    ],
)
def test_non_local_urls_are_refused(url: str) -> None:
    with pytest.raises(UnsafeTargetError):
        check_local_url(url)


def test_local_urls_are_accepted() -> None:
    assert check_local_url("http://127.0.0.1:8001/") == "http://127.0.0.1:8001"
    assert check_local_url("http://localhost:9000/prefix") == "http://localhost:9000/prefix"


def test_run_refuses_before_sending_anything() -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={})

    case = MirrorCase(name="c", path="/v1/completions")
    with pytest.raises(UnsafeTargetError):
        run_cases([case], {"a": PY, "b": "http://198.51.100.7:8002"}, "m",
                  transport=httpx.MockTransport(handler))
    assert sent == []


def test_parse_sse_aggregates_per_choice() -> None:
    text = (
        'data: {"choices":[{"index":0,"text":"He","finish_reason":null}]}\n\n'
        'data: {"choices":[{"index":1,"delta":{"role":"assistant","content":"Yo"}}]}\n\n'
        ": keep-alive comment\n\n"
        'data: {"choices":[{"index":0,"text":"llo","finish_reason":"stop"}]}\n\n'
        'data: {"choices":[{"index":1,"delta":{"content":"!"},"finish_reason":"length"}]}\n\n'
        'data: {"choices":[],"usage":{"prompt_tokens":1,"completion_tokens":3}}\n\n'
        "data: not json\n\n"
        "data: [DONE]\n\n"
    )
    chunks, aggregate = parse_sse(text)
    assert len(chunks) == 6
    assert chunks[-1] == {"_raw": "not json"}
    assert aggregate == {
        "choices": [
            {"index": 0, "text": "Hello", "finish_reason": "stop"},
            {"index": 1, "text": "Yo!", "finish_reason": "length"},
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 3},
        "done": True,
        "chunk_count": 6,
    }


def test_parity_run_reports_real_differences_only() -> None:
    run = _parity_run()
    assert run.reference == "python"
    found = {(d.case, d.kind, d.path, d.correctness) for d in run.discrepancies}
    assert found == {
        ("max-tokens-513", DiffKind.STATUS, "status", True),
        ("stream-basic", DiffKind.STREAM, "stream.chunks", False),
    }
    status = next(d for d in run.discrepancies if d.kind is DiffKind.STATUS)
    assert (status.side, status.reference, status.reference_value, status.other_value) == (
        "rust", "python", "400", "200",
    )
    by_name = {r.case.name: r for r in run.results}
    assert by_name["basic"].outcomes["python"].status == 200
    assert by_name["basic"].request_body["model"] == "tiny-model"
    stream = by_name["stream-basic"].outcomes["rust"]
    assert stream.chunks is not None and len(stream.chunks) == 4
    assert stream.aggregate is not None
    assert stream.aggregate["choices"][0]["text"] == "Hello world"
    assert stream.content_type == "text/event-stream"
    assert by_name["max-tokens-513"].rules_applied


def test_expectations_are_checked_per_side() -> None:
    case = MirrorCase(name="neg", path="/v1/completions",
                      body={"model": "{model}", "max_tokens": 600},
                      expect={"status": 400, "error_type": "BadRequestError"})
    transport = route({PY: python_server(), RUST: rust_main_server()})
    run = run_cases([case], SIDES, "m", transport=transport)
    expect = [d for d in run.discrepancies if d.kind is DiffKind.EXPECT]
    assert [(d.side, d.path, d.other_value) for d in expect] == [("rust", "status", "200")]
    assert expect[0].reference == "expect"
    assert expect[0].correctness


def test_value_and_schema_differences_are_classed() -> None:
    def server(body: dict[str, object]) -> httpx.MockTransport:
        return httpx.MockTransport(lambda r: httpx.Response(200, json=body))

    ref = {"id": "a", "object": "text_completion", "model": "m",
           "choices": [{"index": 0, "text": "x", "finish_reason": "stop"}],
           "usage": {"prompt_tokens": 1}, "extra": 1}
    other = {"id": "b", "object": "text_completion",
             "choices": [{"index": 0, "text": "y", "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 2}, "added": True}
    transport = route({PY: server(ref), RUST: server(other)})
    run = run_cases([MirrorCase(name="c", path="/v1/completions")], SIDES, "m",
                    transport=transport)
    found = {(d.kind, d.path, d.correctness) for d in run.discrepancies}
    assert found == {
        (DiffKind.SCHEMA, "model", True),
        (DiffKind.SCHEMA, "extra", False),
        (DiffKind.SCHEMA, "added", False),
        (DiffKind.VALUE, "choices[0].text", True),
        (DiffKind.VALUE, "usage.prompt_tokens", False),
    }
    missing = next(d for d in run.discrepancies if d.path == "model")
    assert (missing.reference_value, missing.other_value) == ('"m"', "<absent>")


def test_connection_errors_are_recorded_not_raised() -> None:
    transport = route({PY: python_server()})
    run = run_cases([MirrorCase(name="c", path="/v1/completions",
                                body={"model": "{model}"})], SIDES, "m", transport=transport)
    outcome = run.results[0].outcomes["rust"]
    assert outcome.status is None
    assert outcome.error is not None and "ConnectError" in outcome.error
    [d] = run.discrepancies
    assert (d.kind, d.correctness, d.side) == (DiffKind.ERROR, True, "rust")


def test_non_json_body_is_kept_as_text() -> None:
    plain = httpx.MockTransport(lambda r: httpx.Response(500, text="Internal Server Error"))
    transport = route({PY: plain, RUST: plain})
    run = run_cases([MirrorCase(name="c", path="/v1/completions")], SIDES, "m",
                    transport=transport)
    outcome = run.results[0].outcomes["python"]
    assert outcome.body is None
    assert outcome.text == "Internal Server Error"
    assert run.discrepancies == []
