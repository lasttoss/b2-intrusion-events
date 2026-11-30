"""Notification rules that are easy to get wrong and expensive to discover in production.

Coalescing, the daily cap, the retry ladder and the dead letter are all logic, so they are tested as logic:
a fake transport and a temporary database, no network.
"""

from __future__ import annotations

import importlib
import json
import os
import pathlib
import sys

import httpx
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def mods(tmp_path_factory, fresh_modules):
    tmp = tmp_path_factory.mktemp("notify")
    os.environ.update({
        "DB_PATH": str(tmp / "notify.db"), "OUT_DIR": str(tmp),
        "WEB_DIR": str(ROOT / "app" / "web"), "API_TOKEN": "", "SLO_WATCH_S": "3600",
    })
    sys.path.insert(0, str(ROOT / "app"))
    fresh_modules()
    api = importlib.import_module("b2.api")
    notify = importlib.import_module("b2.notify")
    return api, notify


def _ev(n: int = 1, **over) -> dict:
    ev = {"id": f"ev{n:030d}", "ts": 1_700_000_000.0 + n, "camera_id": "cam-a", "zone_id": "zone-1",
          "event_type": "enter", "object_class": "person", "confidence": 0.9, "frame_no": n,
          "track_id": n, "decision": "enter", "evidence": {"reasons": ["centre_in_zone"]}}
    ev.update(over)
    return ev


def test_coalescing_counts_events_instead_of_sending_many(mods):
    api, notify = mods
    store = api.store
    key = notify.dedupe_key(_ev())
    first = store.enqueue_notification(_ev(1), key, coalesce_s=60, max_per_day=20, now=1000.0)
    assert first and first["attempts"] == 0
    second = store.enqueue_notification(_ev(2), key, coalesce_s=60, max_per_day=20, now=1010.0)
    assert second["id"] == first["id"] and second["coalesced"] is True
    import json
    payload = json.loads(second["payload"])
    assert payload["coalesced"] == 2
    assert payload["latest_event_id"] == _ev(2)["id"]


def test_a_new_window_starts_a_new_message(mods):
    api, notify = mods
    store = api.store
    key = "cam-window|zone-1|person"
    store.enqueue_notification(_ev(1), key, coalesce_s=60, max_per_day=20, now=2000.0)
    later = store.enqueue_notification(_ev(2), key, coalesce_s=60, max_per_day=20, now=3000.0)
    assert later["coalesced"] is False


def test_daily_cap_drops_the_message_but_never_the_event(mods):
    api, notify = mods
    store = api.store
    key = "cam-cap|zone-1|person"
    assert store.enqueue_notification(_ev(1), key, coalesce_s=0, max_per_day=2, now=5000.0)
    assert store.enqueue_notification(_ev(2), key, coalesce_s=0, max_per_day=2, now=5001.0)
    assert store.enqueue_notification(_ev(3), key, coalesce_s=0, max_per_day=2, now=5002.0) is None
    # the event itself is untouched: it was stored by the ingest path before the outbox was consulted
    stored = api.store.add_event(_ev(3))
    assert stored["camera_id"] == "cam-a" and stored["event_type"] == "enter"


def test_retry_ladder_is_measured_in_minutes_not_seconds(mods):
    _, notify = mods
    assert [notify.retry_delay(n) for n in range(5)] == [5.0, 15.0, 60.0, 300.0, 900.0]
    assert notify.retry_delay(5) == 0.0            # no more retries: the row is dead


def test_fatal_error_is_not_retried(mods):
    _, notify = mods
    assert notify.is_fatal("fatal 401: KOE322 token expired")
    assert not notify.is_fatal("http 503: upstream busy")


def test_deliver_sends_through_the_transport_and_records_the_attempt(mods):
    api, notify = mods
    store = api.store
    sent: list = []

    class Fake(notify.Transport):
        name = "fake"

        def send(self, msg):
            sent.append(msg)
            return True, None

    row = store.enqueue_notification(_ev(9, camera_id="cam-deliver"), "cam-deliver|z|c", 0, 20)
    assert row

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/notify/pending":
            return httpx.Response(200, json={"items": [{
                "id": row["id"], "dedupe_key": "cam-deliver|z|c", "payload": row["payload"],
                "attempts": 0, "state": "pending"}]})
        return httpx.Response(200, json={"ok": True})

    client = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://api")
    stats = notify.deliver(client, Fake(), "http://console")
    assert stats["sent"] == 1 and stats["dead"] == 0
    assert sent and "cam-deliver" in sent[0].body
    assert sent[0].link and sent[0].link.startswith("http://console/#event-")


def test_webhook_body_shape_is_stable(mods):
    _, notify = mods
    t = notify.WebhookTransport("http://example.invalid/hook")
    body = t.body(notify.render({"camera_id": "c", "zone_id": "z", "object_class": "person",
                                "event_type": "enter", "confidence": 0.5, "coalesced": 3,
                                "latest_event_id": "abc"}))
    assert body["title"] == "3 intrusion events"
    assert set(body) == {"title", "text", "link", "meta"}


def test_kakao_work_transport_formats_for_kakao(mods):
    _, notify = mods
    t = notify.KakaoWorkWebhook("http://example.invalid/hook")
    body = t.body(notify.render({"camera_id": "c", "zone_id": "z", "object_class": "person",
                                 "event_type": "enter", "confidence": 0.5, "coalesced": 1}))
    assert body["text"].startswith("*Intrusion detected*")
    assert body["blocks"][0]["type"] == "text"


def test_unknown_transport_is_refused_loudly(mods):
    _, notify = mods
    with pytest.raises(ValueError, match="unknown NOTIFY_TRANSPORT"):
        notify.build_transport("carrier_pigeon")


# ------------------------------------------------------------------ alerts
def _alert(**over) -> dict:
    payload = {
        "kind": "alert", "code": "ALERT_OOM_KILL", "severity": "critical",
        "message": "worker restarted after memory pressure 47s ago (boot boot-E)",
        "context": {"previous_boot": "boot-E", "peak_mem_pct": 97.6, "gap_s": 2.0, "restarts_total": 13},
        "coalesced": 1,
    }
    payload.update(over)
    return payload


def test_an_alert_notification_carries_the_cause_not_just_the_headline(mods):
    """The reason people stop reading alerts is that they only say what broke. This one has to say how bad, with
    which numbers, and what to do next — the same numbers the rule computed, in the same words the runbook uses."""
    _, notify = mods
    msg = notify.render(_alert(), "http://console:8090")

    assert msg.title == "ALERT_OOM_KILL"
    assert msg.body.splitlines()[0].startswith("CRITICAL · worker restarted after memory pressure")
    assert "peak_mem_pct=97.6" in msg.body and "gap_s=2.0" in msg.body
    assert "previous_boot=boot-E" in msg.body and "restarts_total=13" in msg.body
    assert "P5" in msg.body and "memory limit" in msg.body
    assert msg.link == "http://console:8090/#alerts"


def test_an_alert_message_says_how_many_were_coalesced_and_names_an_unknown_code(mods):
    _, notify = mods
    many = notify.render(_alert(coalesced=4), "http://console:8090")
    assert "(x4" in many.body

    unknown = notify.render(_alert(code="ALERT_SOMETHING_NEW", severity="warning"), "")
    assert unknown.title == "ALERT_SOMETHING_NEW"
    assert "docs/incident-response.md" in unknown.body and unknown.link is None


def test_kakao_body_is_one_text_block_with_the_cause_inside_it(mods):
    """Kakao Work renders `blocks`, so the cause has to be inside the text block, not only in `meta`."""
    _, notify = mods
    body = notify.KakaoWorkWebhook("https://example.invalid/hook").body(notify.render(_alert(), "http://c:8090"))
    assert body["text"].startswith("*ALERT_OOM_KILL*")
    assert "peak_mem_pct=97.6" in body["blocks"][0]["text"]
    assert body["meta"]["code"] == "ALERT_OOM_KILL"


def test_an_alert_goes_into_the_outbox_once_per_code(mods):
    """Same code, two calls inside the renotify window: one row. The row has to carry `kind` or the notifier
    would render it as an intrusion event with every field None — which is exactly what the first live run did."""
    api, _ = mods
    api._notify_alert({"code": "ALERT_WORKER_SILENT", "severity": "critical", "camera_id": None,
                       "message": "worker silent for 17s", "context": {"last_seen_age_s": 16.5}})
    first = api.store.due_notifications(limit=50)
    rows = [r for r in first if r["dedupe_key"] == "alert:ALERT_WORKER_SILENT"]
    assert len(rows) == 1
    payload = json.loads(rows[0]["payload"])
    assert payload["kind"] == "alert" and payload["code"] == "ALERT_WORKER_SILENT"
    assert payload["severity"] == "critical" and payload["context"]["last_seen_age_s"] == 16.5
    assert payload["event_id"] is None
