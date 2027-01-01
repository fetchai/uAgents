"""Parameter extraction must not use a model that OpenAI is shutting down (#1000)."""

import pytest

tools = pytest.importorskip("uagents_adapter.crewai.tools")


def test_default_model_is_not_the_shut_down_one():
    assert tools.DEFAULT_PARAM_EXTRACTION_MODEL != "gpt-4o"


def test_environment_overrides_the_model(monkeypatch):
    monkeypatch.setenv("UAGENTS_PARAM_EXTRACTION_MODEL", "my-model")
    assert tools._param_extraction_model() == "my-model"


def test_default_used_when_environment_is_empty(monkeypatch):
    monkeypatch.delenv("UAGENTS_PARAM_EXTRACTION_MODEL", raising=False)
    assert tools._param_extraction_model() == tools.DEFAULT_PARAM_EXTRACTION_MODEL


def test_extraction_requests_the_configured_model(monkeypatch):
    captured = {}

    class FakeCompletions:
        def create(self, **kwargs):
            captured.update(kwargs)
            message = type("M", (), {"content": '{"a": "1"}'})()
            choice = type("C", (), {"message": message})()
            return type("R", (), {"choices": [choice]})()

    class FakeClient:
        def __init__(self, **_kwargs):
            self.chat = type("Chat", (), {"completions": FakeCompletions()})()

    monkeypatch.setattr(tools, "has_openai", True)
    monkeypatch.setattr(tools, "OpenAI", FakeClient)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("UAGENTS_PARAM_EXTRACTION_MODEL", "my-model")

    result = tools.extract_params_from_text("text", ["a"])

    assert captured["model"] == "my-model"
    assert result == {"a": "1"}
