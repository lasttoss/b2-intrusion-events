"""The AI client must speak the OpenAI standard, and must never leak the key."""

from __future__ import annotations

import json
import logging

import httpx
import pytest

from b2.llm import LlmConfig, LlmDisabled, LlmError, chat, chat_json

KEY = "sk-test-abcdefghijklmnopqrstuvwxyz012345"


def config_for(handler, *, enabled: bool = True) -> LlmConfig:
    return LlmConfig(base_url="https://example.test/v1", model="gpt-test",
                     api_key=KEY if enabled else "", enabled=enabled, timeout_s=5.0, retries=0)


def client_for(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), timeout=5.0)


def ok_body(text: str = "hello") -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


def test_request_follows_the_openai_standard():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=ok_body("commit message"))

    result = chat([{"role": "user", "content": "hi"}],
                  config=config_for(handler), client=client_for(handler))

    # the standard path, not a provider-specific one
    assert seen["url"] == "https://example.test/v1/chat/completions"
    assert seen["auth"] == f"Bearer {KEY}"
    assert seen["body"]["model"] == "gpt-test"
    assert seen["body"]["messages"] == [{"role": "user", "content": "hi"}]
    assert "response_format" not in seen["body"]
    assert result.text == "commit message"
    assert result.attempts == 1


def test_json_schema_response_format_is_used_when_a_schema_is_given():
    seen: dict = {}
    schema = {"name": "x", "strict": True, "schema": {"type": "object"}}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=ok_body(json.dumps({"ok": True})))

    parsed = chat_json([{"role": "user", "content": "hi"}], schema=schema,
                       config=config_for(handler), client=client_for(handler))

    assert seen["body"]["response_format"] == {"type": "json_schema", "json_schema": schema}
    assert parsed == {"ok": True}


def test_disabled_config_raises_instead_of_calling_out():
    called = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        called["n"] += 1
        return httpx.Response(200, json=ok_body())

    with pytest.raises(LlmDisabled):
        chat([{"role": "user", "content": "hi"}],
             config=config_for(handler, enabled=False), client=client_for(handler))
    assert called["n"] == 0


def test_from_env_needs_an_explicit_switch_and_a_key():
    on = LlmConfig.from_env({"AI_ENABLED": "1", "AI_API_KEY": KEY, "AI_MODEL": "m"})
    off = LlmConfig.from_env({"AI_ENABLED": "0", "AI_API_KEY": KEY})
    no_key = LlmConfig.from_env({"AI_ENABLED": "1"})
    assert on.enabled and on.model == "m"
    assert not off.enabled
    assert not no_key.enabled, "a key must never be invented or read from a file"


def test_http_error_message_never_contains_the_key():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "bad request"})

    with pytest.raises(LlmError) as excinfo:
        chat([{"role": "user", "content": "hi"}],
             config=config_for(handler), client=client_for(handler))
    assert KEY not in str(excinfo.value)


def test_transport_failure_message_never_contains_the_key():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(LlmError) as excinfo:
        chat([{"role": "user", "content": "hi"}],
             config=config_for(handler), client=client_for(handler))
    assert KEY not in str(excinfo.value)


def test_malformed_body_is_reported_as_llm_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"nope": True})

    with pytest.raises(LlmError):
        chat([{"role": "user", "content": "hi"}],
             config=config_for(handler), client=client_for(handler))


def test_success_log_contains_no_key(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=ok_body("fine"))

    with caplog.at_level(logging.INFO):
        chat([{"role": "user", "content": "hi"}],
             config=config_for(handler), client=client_for(handler))
    assert "llm ok" in caplog.text
    assert KEY not in caplog.text
