"""Minimal client for the OpenAI-compatible chat completions API.

Deliberately one small module, because the project only needs one shape:

    POST {AI_BASE_URL}/chat/completions
    {"model": ..., "messages": [...], "temperature": ..., "response_format": {...}}

Nothing provider-specific is hardcoded: the same code runs against api.openai.com,
a corporate gateway, or a local server, because they all speak this standard.
The API key is read from the environment, never written to disk, and never
included in an exception message or a log line.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Any

import httpx

log = logging.getLogger("b2.llm")

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4.1-mini"
CHAT_PATH = "/chat/completions"


class LlmDisabled(RuntimeError):
    """Raised when AI features are switched off or unconfigured."""


class LlmError(RuntimeError):
    """The endpoint answered with an error, a malformed body, or timed out."""


@dataclass(frozen=True)
class LlmConfig:
    base_url: str
    model: str
    api_key: str
    enabled: bool
    timeout_s: float = 20.0
    retries: int = 2

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "LlmConfig":
        env = os.environ if env is None else env
        enabled = env.get("AI_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}
        base_url = (env.get("AI_BASE_URL") or DEFAULT_BASE_URL).strip()
        model = (env.get("AI_MODEL") or DEFAULT_MODEL).strip()
        api_key = (env.get("AI_API_KEY") or "").strip()
        try:
            timeout_s = float(env.get("AI_TIMEOUT_S") or 20)
        except ValueError:
            timeout_s = 20.0
        return cls(base_url=base_url, model=model, api_key=api_key,
                   enabled=enabled and bool(api_key), timeout_s=timeout_s)

    @property
    def chat_url(self) -> str:
        return self.base_url.rstrip("/") + CHAT_PATH


@dataclass
class LlmResult:
    text: str
    model: str
    latency_ms: int
    attempts: int


def _redact(text: str, secret: str) -> str:
    """Belt and braces: nothing that leaves this module may contain the key."""
    if secret and len(secret) >= 8:
        return text.replace(secret, "<redacted>")
    return text


def chat(
    messages: list[dict[str, str]],
    *,
    config: LlmConfig | None = None,
    response_schema: dict[str, Any] | None = None,
    temperature: float = 0.0,
    client: httpx.Client | None = None,
) -> LlmResult:
    """Send one chat completion request and return the assistant text.

    Raises LlmDisabled when AI is off (callers treat that as "skip", not as a
    failure) and LlmError when the endpoint fails after the retries.
    """
    config = config or LlmConfig.from_env()
    if not config.enabled:
        raise LlmDisabled(
            "AI is disabled or unconfigured: set AI_ENABLED=1 plus AI_BASE_URL, "
            "AI_MODEL and AI_API_KEY (the key is read from the environment only)"
        )

    body: dict[str, Any] = {
        "model": config.model,
        "messages": messages,
        "temperature": temperature,
    }
    if response_schema is not None:
        body["response_format"] = {"type": "json_schema", "json_schema": response_schema}

    headers = {"Content-Type": "application/json",
               "Authorization": f"Bearer {config.api_key}"}
    owns_client = client is None
    http = client or httpx.Client(timeout=config.timeout_s)
    started = time.monotonic()
    last_error = ""
    try:
        for attempt in range(1, config.retries + 2):
            try:
                response = http.post(config.chat_url, headers=headers, json=body)
            except httpx.HTTPError as exc:          # timeout, DNS, connection reset
                last_error = f"{type(exc).__name__}"
                if attempt <= config.retries:
                    time.sleep(min(2 ** attempt * 0.5, 5.0))
                    continue
                raise LlmError(_redact(f"request failed: {last_error}", config.api_key)) from None

            if response.status_code >= 400:
                last_error = f"HTTP {response.status_code}"
                if response.status_code in {429, 500, 502, 503, 504} and attempt <= config.retries:
                    time.sleep(min(2 ** attempt * 0.5, 5.0))
                    continue
                raise LlmError(_redact(f"endpoint rejected the request: {last_error}", config.api_key))

            try:
                payload = response.json()
                text = payload["choices"][0]["message"]["content"]
            except (KeyError, IndexError, ValueError, TypeError):
                raise LlmError("endpoint answered with a body that is not a chat completion") from None

            latency_ms = int((time.monotonic() - started) * 1000)
            log.info("llm ok model=%s latency_ms=%d attempts=%d", config.model, latency_ms, attempt)
            return LlmResult(text=text, model=config.model, latency_ms=latency_ms, attempts=attempt)
    finally:
        if owns_client:
            http.close()

    raise LlmError(_redact(f"request failed: {last_error}", config.api_key))  # pragma: no cover


def chat_json(
    messages: list[dict[str, str]],
    *,
    schema: dict[str, Any],
    config: LlmConfig | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Chat that must answer JSON matching ``schema`` (strict json_schema mode)."""
    result = chat(messages, config=config, response_schema=schema, client=client)
    try:
        parsed = json.loads(result.text)
    except ValueError:
        raise LlmError("endpoint returned text that is not JSON") from None
    if not isinstance(parsed, dict):
        raise LlmError("endpoint returned JSON that is not an object")
    return parsed
