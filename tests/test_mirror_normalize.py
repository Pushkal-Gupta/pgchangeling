import pytest

from shapeshifter.mirror import normalize_json, parse_path


def test_ids_become_positional_placeholders_and_shared_ids_stay_equal() -> None:
    body = {"id": "chatcmpl-abc", "choices": [{"message": {"tool_calls": [
        {"id": "call_1"}, {"id": "call_2"}, {"id": "call_1"}]}}]}
    out, rules = normalize_json(body)
    calls = out["choices"][0]["message"]["tool_calls"]
    # Numbered by first appearance in sorted-key order, so the same on every side.
    assert [c["id"] for c in calls] == ["<id:0>", "<id:1>", "<id:0>"]
    assert out["id"] == "<id:2>"
    assert any("placeholder" in r for r in rules)


def test_volatile_fields_are_canonicalized() -> None:
    body = {
        "created": 1700000123,
        "created_at": "2026-01-01T00:00:00Z",
        "system_fingerprint": "fp-1",
        "request_id": "req-9",
        "usage": {"prompt_tokens": 3, "prompt_time_ms": 1.5, "queue_latency": 0.2,
                  "total_tokens": 5},
        "score": 0.123456789,
        "flag": True,
        "count": 3,
    }
    out, rules = normalize_json(body)
    assert out == {
        "count": 3,
        "created": "<ts>",
        "created_at": "<ts>",
        "flag": True,
        "request_id": "<id:0>",
        "score": 0.1235,
        "usage": {"prompt_tokens": 3, "total_tokens": 5},
    }
    assert list(out) == sorted(out)
    assert "drop system_fingerprint" in rules
    assert "drop usage.prompt_time_ms" in rules


def test_error_message_text_is_masked_but_presence_kept() -> None:
    a, _ = normalize_json({"error": {"message": "max_tokens too big", "type": "BadRequestError"}})
    b, _ = normalize_json({"error": {"message": "invalid max_tokens", "type": "BadRequestError"}})
    c, _ = normalize_json({"error": {"message": "", "type": "BadRequestError"}})
    assert a == b == {"error": {"message": "<message>", "type": "BadRequestError"}}
    assert c["error"]["message"] == ""
    legacy, _ = normalize_json({"object": "error", "message": "x", "type": "T"})
    assert legacy["message"] == "<message>"
    exact, _ = normalize_json({"error": {"message": "x"}}, exact_error_message=True)
    assert exact["error"]["message"] == "x"


def test_message_outside_errors_is_kept() -> None:
    out, _ = normalize_json({"choices": [{"message": {"content": "hi"}}]})
    assert out["choices"][0]["message"] == {"content": "hi"}


def test_extra_drop_paths_with_wildcards_and_indices() -> None:
    body = {"choices": [{"logprobs": {"a": 1}, "text": "x"}, {"logprobs": None, "text": "y"}],
            "usage": {"prompt_tokens": 1}}
    out, rules = normalize_json(body, drop=["choices[*].logprobs", "usage.prompt_tokens"])
    assert out == {"choices": [{"text": "x"}, {"text": "y"}], "usage": {}}
    out2, _ = normalize_json(body, drop=["choices[1].text"])
    assert out2["choices"][1] == {}  # the null logprobs field reads as absent
    assert out2["choices"][0]["text"] == "x"
    assert "drop choices[*].logprobs" in rules


def test_parse_path() -> None:
    assert parse_path("choices[*].logprobs") == ["choices", "*", "logprobs"]
    assert parse_path("a.b[2][*].c") == ["a", "b", 2, "*", "c"]
    for bad in ["", "a..b", "a[", "a[x]", ".a"]:
        with pytest.raises(ValueError):
            parse_path(bad)


def test_null_field_counts_as_absent_but_null_list_items_stay():
    from shapeshifter.mirror import normalize_json

    a, rules = normalize_json({"error": None, "output": [{"phase": None, "text": "x"}],
                               "top": [None, {"a": 1.0}]})
    b, _ = normalize_json({"output": [{"text": "x"}], "top": [None, {"a": 1.0}]})
    assert a == b
    assert a["top"][0] is None
    assert any("null" in r for r in rules)
