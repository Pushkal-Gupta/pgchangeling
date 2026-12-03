from pathlib import Path

import pytest
from _mirror_fakes import CASES_TOML

from pgchangeling.mirror import MirrorCase, load_cases, parse_cases


def test_load_cases_applies_defaults_and_expands_sweeps(tmp_path: Path) -> None:
    path = tmp_path / "cases.toml"
    path.write_text(CASES_TOML, encoding="utf-8")
    cases = load_cases(path)
    assert [c.name for c in cases] == [
        "basic", "stream-basic", "negative-max-tokens", "max-tokens-16", "max-tokens-513",
    ]
    basic = cases[0]
    assert basic.method == "POST"
    assert basic.path == "/v1/completions"
    assert basic.tags == ["completions"]
    assert basic.body == {"model": "{model}", "prompt": "Hello", "temperature": 0, "max_tokens": 2}
    assert cases[1].stream is True
    assert cases[2].expect is not None
    assert cases[2].expect.status == 400
    assert cases[2].expect.error_type == "BadRequestError"
    sweep = cases[4]
    assert sweep.body["max_tokens"] == 513
    assert sweep.body["prompt"] == "Hi"
    assert sweep.normalize == ["choices[*].logprobs"]
    assert "sweep:max_tokens" in sweep.tags


def test_model_placeholder_is_substituted_at_run_time() -> None:
    case = MirrorCase(name="c", path="/v1/completions",
                      body={"model": "{model}", "messages": [{"content": "use {model}"}]})
    assert case.render_body("tiny-model") == {
        "model": "tiny-model", "messages": [{"content": "use tiny-model"}],
    }
    assert case.body["model"] == "{model}"


def test_sweep_names_for_non_scalar_values() -> None:
    cases = parse_cases(
        '[[sweep]]\nname = "stop"\npath = "/v1/completions"\nparam = "stop"\n'
        'values = [["a", "b"], true, "x"]\n'
    )
    assert [c.name for c in cases] == ['stop-["a", "b"]', "stop-true", "stop-x"]
    assert cases[0].body == {"stop": ["a", "b"]}


def test_dotted_sweep_param_sets_nested_field() -> None:
    cases = parse_cases(
        '[[sweep]]\nname = "s"\npath = "/v1/chat/completions"\nparam = "stream_options.x"\n'
        'values = [1]\njson = { stream_options = { include_usage = true } }\n'
    )
    assert cases[0].body == {"stream_options": {"include_usage": True, "x": 1}}


@pytest.mark.parametrize(
    "toml_text",
    [
        '[[case]]\nname = "a"\npath = "/v1/x"\n[[case]]\nname = "a"\npath = "/v1/y"\n',
        '[[case]]\nname = "a"\npath = "http://evil.example/v1"\n',
        '[[case]]\nname = "a"\npath = "//evil.example/v1"\n',
        '[[case]]\nname = "a"\npath = "/v1/x"\nmethod = "DELETE"\n',
        '[[case]]\nname = "a"\npath = "/v1/x"\nsurprise = 1\n',
        '[[case]]\nname = "a"\npath = "/v1/x"\nnormalize = ["choices[*"]\n',
        '[[sweep]]\nname = "s"\npath = "/v1/x"\nparam = "p"\nvalues = []\n',
        '[[sweep]]\nname = "s"\npath = "/v1/x"\nvalues = [1]\n',
        'unknown = 1\n',
    ],
)
def test_invalid_case_files_are_rejected(toml_text: str) -> None:
    with pytest.raises(ValueError):
        parse_cases(toml_text)


def test_body_key_is_not_silently_dropped():
    import pytest as _pytest

    from pgchangeling.mirror import parse_cases

    with _pytest.raises(ValueError, match="json"):
        parse_cases('[[case]]\nname = "x"\npath = "/v1/completions"\nbody = { prompt = "Hi" }\n')
