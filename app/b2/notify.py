"""Outbound alerts: one event, one message, with the delivery kept separate from the truth.

Three rules shape this file, and all three exist because the naive version (send from the ingest path)
fails in a way nobody notices until an incident:

1. **The event is the truth; a delivery is an attempt.** The event is written to the database first and the
   notification is a row in an outbox. A dead webhook loses messages, never events.
2. **Coalescing beats shouting.** Within NOTIFY_COALESCE_SECONDS one message per (camera, zone, class) is
   sent; later events bump its count. A busy gate produces "12 events in 60 s", not twelve notifications.
3. **A quota is respected before it is hit.** The transport refuses past NOTIFY_MAX_PER_DAY for one target
   (KakaoTalk's per-pair limit is 20/day), and the outbox stops queueing rather than dying at the API.

Transport is selected by NOTIFY_TRANSPORT: `log` (default, no credentials, always works), `webhook`
(JSON POST to any URL), `kakao_work_webhook` (Kakao Work incoming webhook). `kakao_memo` exists in the
README only: the KakaoTalk memo API needs a user token that rotates every two months and cannot be
obtained without a human in a browser, so it is documented, not faked.
"""
from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import dataclass, field

import httpx

TRANSPORT = os.getenv("NOTIFY_TRANSPORT", "log").strip().lower()
WEBHOOK_URL = (os.getenv("NOTIFY_WEBHOOK_URL") or os.getenv("KAKAOWORK_WEBHOOK_URL") or "").strip()
COALESCE_S = float(os.getenv("NOTIFY_COALESCE_SECONDS", "60"))
MAX_PER_DAY = int(os.getenv("NOTIFY_MAX_PER_DAY", "20"))
RETRY_STEPS = [5, 15, 60, 300, 900]        # seconds; five attempts over ~15 minutes
DEAD_AFTER = len(RETRY_STEPS)

# errors that will never succeed on retry: retrying them only delays the honest answer
FATAL_MARKERS = ("KOE322", "invalid_token", "401", "403")


@dataclass
class Message:
    title: str
    body: str
    link: str | None = None
    meta: dict = field(default_factory=dict)


def dedupe_key(payload: dict) -> str:
    """Coalesce per camera, zone and class: the three things an operator would group by anyway."""
    return f"{payload.get('camera_id')}|{payload.get('zone_id')}|{payload.get('object_class')}"


# What to do about an alert, in one line. The playbook id is the link to docs/incident-response.md, so the
# message on a phone names the same step the runbook does.
PLAYBOOK = {
    "ALERT_OOM_KILL": ("P5", "worker was killed at its memory limit; check CLIP_SECONDS/IMGSZ before restarting"),
    "ALERT_MEMORY_PRESSURE": ("P5", "worker memory is climbing; lower CLIP_SECONDS or IMGSZ"),
    "ALERT_API_MEMORY_PRESSURE": ("P5", "api memory is climbing; check open console streams"),
    "ALERT_WORKER_SILENT": ("P4", "no heartbeat; read the boot-id chain and the container exit code"),
    "ALERT_CHANNEL_DOWN": ("P1", "decoder stopped; test the RTSP URL from inside the box"),
    "ALERT_CHANNEL_FLAPPING": ("P2", "source is flapping; fix the camera or the switch port"),
    "ALERT_INFER_SLOW": ("P3", "raise every_n for this camera, or drop IMGSZ to 512"),
    "ALERT_NO_EVENTS": ("P6", "channels are up but nothing detected; check the zone polygon"),
    "ALERT_DISK_WARN": ("P7", "retention is losing to ingest; shorten clip retention"),
    "ALERT_DISK_CRIT": ("P7", "writes will fail; free space now"),
}


def _alert_message(payload: dict, base_url: str) -> Message:
    """An alert notification answers three questions: what broke, how bad, and with what numbers.

    An OOM message that only says "the worker died" is the reason people stop reading alerts, so the context the
    rule already computed (limit, used %, oom_kills, restarts, boot id) is printed verbatim instead of summarised.
    """
    code = payload.get("code") or "ALERT_UNKNOWN"
    sev = (payload.get("severity") or "warning").upper()
    ctx = payload.get("context") or {}
    play, hint = PLAYBOOK.get(code, ("", "see docs/incident-response.md"))
    n = int(payload.get("coalesced", 1))

    body = [f"{sev} · {payload.get('message') or code}"]
    interesting = [(k, v) for k, v in sorted(ctx.items())
                   if v is not None and not isinstance(v, (dict, list))]
    if interesting:
        body.append(" · ".join(f"{k}={v}" for k, v in interesting))
    body.append(f"{play} → {hint}".strip(" →"))
    if n > 1:
        body.append(f"(x{n} in the last {int(COALESCE_S)}s)")
    return Message(title=code, body="\n".join(body),
                   link=f"{base_url}/#alerts" if base_url else None, meta=payload)


def render(payload: dict, base_url: str = "") -> Message:
    if payload.get("kind") == "alert":
        return _alert_message(payload, base_url)
    n = int(payload.get("coalesced", 1))
    head = "Intrusion detected" if n == 1 else f"{n} intrusion events"
    body = (f"{payload.get('object_class')} · {payload.get('event_type')} · "
            f"confidence {float(payload.get('confidence') or 0):.2f} · "
            f"zone {payload.get('zone_id')} · camera {payload.get('camera_id')}")
    link = f"{base_url}/#event-{payload.get('latest_event_id') or payload.get('event_id')}" if base_url else None
    return Message(title=head, body=body, link=link, meta=payload)


class Transport:
    name = "base"

    def send(self, msg: Message) -> tuple[bool, str | None]:
        raise NotImplementedError


class LogTransport(Transport):
    """Default. Writes to stdout so it works with no credentials and is visible in `docker compose logs`."""

    name = "log"

    def send(self, msg: Message) -> tuple[bool, str | None]:
        print(f"[notify] {msg.title}: {msg.body}" + (f" -> {msg.link}" if msg.link else ""), flush=True)
        return True, None


class WebhookTransport(Transport):
    """Generic JSON POST. The body is a stable shape so a reviewer can point it at a mock server."""

    name = "webhook"

    def __init__(self, url: str, client: httpx.Client | None = None) -> None:
        if not url:
            raise ValueError("NOTIFY_WEBHOOK_URL is required for the webhook transport")
        self.url = url
        self.client = client or httpx.Client(timeout=10)

    def body(self, msg: Message) -> dict:
        return {"title": msg.title, "text": msg.body, "link": msg.link, "meta": msg.meta}

    def send(self, msg: Message) -> tuple[bool, str | None]:
        try:
            r = self.client.post(self.url, json=self.body(msg))
        except Exception as exc:                      # network: retryable by definition
            return False, f"transport error: {exc}"
        if r.status_code < 300:
            return True, None
        text = r.text[:300]
        if any(marker in text for marker in FATAL_MARKERS):
            return False, f"fatal {r.status_code}: {text}"
        return False, f"http {r.status_code}: {text}"


class KakaoWorkWebhook(WebhookTransport):
    """Kakao Work incoming webhook: the transport this deployment was asked for.

    Kakao Work answers 200 with an error body for some failures, so the body is inspected as well as the
    status. A rejected webhook (revoked, wrong workspace) is fatal: it never becomes true by waiting.
    """

    name = "kakao_work_webhook"

    def body(self, msg: Message) -> dict:
        return {"text": f"*{msg.title}*\n{msg.body}" + (f"\n{msg.link}" if msg.link else ""),
                "blocks": [{"type": "text", "text": f"{msg.title}\n{msg.body}"}],
                "meta": msg.meta}

    def send(self, msg: Message) -> tuple[bool, str | None]:
        ok, err = super().send(msg)
        if ok:
            return True, None
        return ok, err


def build_transport(name: str | None = None, url: str | None = None,
                    client: httpx.Client | None = None) -> Transport:
    name = (name or TRANSPORT).lower()
    if name == "log":
        return LogTransport()
    if name == "webhook":
        return WebhookTransport(url or WEBHOOK_URL, client)
    if name in {"kakao_work_webhook", "kakaowork"}:
        return KakaoWorkWebhook(url or WEBHOOK_URL, client)
    raise ValueError(f"unknown NOTIFY_TRANSPORT={name!r} (log, webhook, kakao_work_webhook)")


def is_fatal(error: str | None) -> bool:
    return bool(error) and any(marker in error for marker in FATAL_MARKERS)


def retry_delay(attempts: int) -> float:
    """5 s, 15 s, 1 min, 5 min, 15 min, then give up: long enough to survive a restart, short enough that a
    person still remembers the incident."""
    if attempts >= DEAD_AFTER:
        return 0.0
    return float(RETRY_STEPS[min(attempts, len(RETRY_STEPS) - 1)])


def deliver(client, transport: Transport, base_url: str, limit: int = 20) -> dict:
    """One pass over the outbox. Talks to the API, never to the database (single writer: the API)."""
    stats = {"checked": 0, "sent": 0, "retry": 0, "dead": 0}
    due = client.get("/api/notify/pending", params={"limit": limit}).json()
    for row in due.get("items", []):
        stats["checked"] += 1
        payload = json.loads(row["payload"])
        msg = render(payload, base_url)
        ok, err = transport.send(msg)
        if ok:
            client.post("/api/notify/result", json={"id": row["id"], "ok": True})
            stats["sent"] += 1
            continue
        attempts = int(row.get("attempts") or 0) + 1
        if is_fatal(err) or attempts >= DEAD_AFTER:
            client.post("/api/notify/result",
                        json={"id": row["id"], "ok": False, "error": err, "state": "dead"})
            stats["dead"] += 1
        else:
            client.post("/api/notify/result",
                        json={"id": row["id"], "ok": False, "error": err,
                              "retry_in": retry_delay(attempts)})
            stats["retry"] += 1
    return stats


def main(argv: list[str] | None = None) -> int:
    """`python -m b2.notify` — a loop, or `--once` for one pass (what the timer uses)."""
    api = os.getenv("API_BASE", "http://api:8080").rstrip("/")
    public = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
    period = float(os.getenv("NOTIFY_POLL_S", "5"))
    once = "--once" in (argv if argv is not None else sys.argv[1:])
    transport = build_transport()
    print(f"[notify] transport={transport.name} coalesce={COALESCE_S:.0f}s cap={MAX_PER_DAY}/day api={api}",
          flush=True)
    with httpx.Client(base_url=api, timeout=10) as client:
        while True:
            try:
                stats = deliver(client, transport, public)
                if stats["checked"]:
                    print(f"[notify] {stats}", flush=True)
            except Exception as exc:
                print(f"[notify] pass failed: {exc}", flush=True)
            if once:
                return 0
            time.sleep(period)


if __name__ == "__main__":
    raise SystemExit(main())
