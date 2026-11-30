"""The send path itself: what one HTTP answer means for the retry ladder.

`test_notify.py` covers the outbox rules with a fake transport. This file covers the transports: the split
between "try again in five minutes" and "this will never work", which is the difference between a dead
letter and an infinite retry loop against a revoked webhook.
"""
from __future__ import annotations

import importlib

import httpx
import pytest

PAYLOAD = {"camera_id": "cam-1", "zone_id": "z1", "object_class": "person", "event_type": "enter",
           "confidence": 0.82, "coalesced": 1, "latest_event_id": "ev1"}


@pytest.fixture(scope="module")
def notify(fresh_modules):
    fresh_modules()
    return importlib.import_module("b2.notify")


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_a_500_is_retryable_not_fatal(notify):
    t = notify.WebhookTransport("http://hook.invalid/x",
                                _client(lambda request: httpx.Response(500, text="upstream busy")))
    ok, err = t.send(notify.render(PAYLOAD))
    assert ok is False
    assert err == "http 500: upstream busy"
    assert notify.is_fatal(err) is False


def test_a_401_with_a_token_marker_is_fatal(notify):
    t = notify.WebhookTransport("http://hook.invalid/x",
                                _client(lambda request: httpx.Response(401, text="invalid_token: revoked")))
    ok, err = t.send(notify.render(PAYLOAD))
    assert ok is False and err.startswith("fatal 401:")
    assert notify.is_fatal(err) is True                  # retrying a revoked token only delays the truth


def test_a_204_is_success_and_the_body_is_the_documented_shape(notify):
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        import json
        seen.update(json.loads(request.content))
        return httpx.Response(204)

    t = notify.WebhookTransport("http://hook.invalid/x", _client(handler))
    ok, err = t.send(notify.render(PAYLOAD, "http://console"))
    assert (ok, err) == (True, None)
    assert seen["title"] == "Intrusion detected"
    assert "person · enter" in seen["text"]
    assert seen["link"] == "http://console/#event-ev1"
    assert seen["meta"]["camera_id"] == "cam-1"


def test_a_connection_error_is_retryable(notify):
    def handler(request):
        raise httpx.ConnectError("connection refused")

    t = notify.WebhookTransport("http://hook.invalid/x", _client(handler))
    ok, err = t.send(notify.render(PAYLOAD))
    assert ok is False and err.startswith("transport error:")
    assert notify.is_fatal(err) is False


def test_kakao_work_webhook_posts_the_kakao_shape_and_flags_a_revoked_hook(notify):
    bodies: list[dict] = []
    answers = [httpx.Response(200, text="ok"), httpx.Response(400, text="KOE322 invalid token")]

    def handler(request: httpx.Request) -> httpx.Response:
        import json
        bodies.append(json.loads(request.content))
        return answers[len(bodies) - 1]

    t = notify.build_transport("kakao_work_webhook", "http://kakao.invalid/hook", _client(handler))
    assert t.name == "kakao_work_webhook" and isinstance(t, notify.KakaoWorkWebhook)
    assert t.send(notify.render(PAYLOAD)) == (True, None)
    assert bodies[0]["text"].startswith("*Intrusion detected*")
    assert bodies[0]["blocks"][0]["type"] == "text"
    assert bodies[0]["meta"]["zone_id"] == "z1"

    ok, err = t.send(notify.render(PAYLOAD))
    assert ok is False and notify.is_fatal(err) is True


def test_the_webhook_transport_refuses_to_run_without_a_url(notify):
    with pytest.raises(ValueError, match="NOTIFY_WEBHOOK_URL"):
        notify.WebhookTransport("")
    log = notify.build_transport("log")
    assert log.name == "log" and log.send(notify.render(PAYLOAD)) == (True, None)


def test_deliver_dead_letters_a_fatal_error_and_schedules_a_retry(notify):
    pending = [
        {"id": "n-dead", "dedupe_key": "a", "payload": notify.json.dumps(PAYLOAD), "attempts": 1},
        {"id": "n-retry", "dedupe_key": "b", "payload": notify.json.dumps(PAYLOAD), "attempts": 0},
    ]
    results: list[dict] = []

    class Fatal(notify.Transport):
        name = "fatal"

        def send(self, msg):
            return (False, "fatal 401: invalid_token")

    class Flaky(notify.Transport):
        name = "flaky"

        def send(self, msg):
            return (False, "http 503: busy")

    def handler(request: httpx.Request) -> httpx.Response:
        import json
        if request.url.path == "/api/notify/pending":
            limit = int(request.url.params.get("limit", 20))
            return httpx.Response(200, json={"items": pending[:limit]})
        results.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    client = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://api")
    stats = notify.deliver(client, Fatal(), "", limit=1)
    assert stats == {"checked": 1, "sent": 0, "retry": 0, "dead": 1}
    assert results[-1]["state"] == "dead" and results[-1]["id"] == "n-dead"

    pending.pop(0)                                     # the dead row is out of the outbox now
    stats = notify.deliver(client, Flaky(), "", limit=1)
    assert stats == {"checked": 1, "sent": 0, "retry": 1, "dead": 0}
    assert results[-1]["retry_in"] == notify.RETRY_STEPS[1]
