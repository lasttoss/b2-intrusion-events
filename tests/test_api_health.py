"""The evidence machine: worker restarts, SLO rules, Prometheus text, media routes and the outbox.

These are the parts of the API that an on-call engineer reads at 03:00. They had no test (`evaluate_slo`,
`worker_health`, `metrics` were 0 % covered), so the restart/OOM heuristic and every alert rule were
assertions in a comment.
"""
from __future__ import annotations

import json
import time

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64


def _event(**over) -> dict:
    base = {"ts": time.time(), "type": "intrusion", "camera_id": "cam-x", "zone_id": "zone-x",
            "event_type": "enter", "object_class": "person", "confidence": 0.8, "frame_no": 1,
            "track_id": 7, "decision": "enter", "evidence": {"reasons": ["centre_in_zone"]}}
    base.update(over)
    return base


def _camera(client, name="Gate", url="rtsp://10.0.0.11:8554/s") -> dict:
    r = client.post("/api/cameras", json={"name": name, "rtsp_url": url})
    assert r.status_code == 201, r.text
    return r.json()


# ---------------------------------------------------------------- worker health
def test_a_new_boot_id_is_a_restart_and_the_oom_hint_comes_from_the_last_heartbeat(api):
    mod, client, store = api.mod, api.client, api.mod.store
    before = mod.WORKER["restarts"]

    first = client.post("/api/worker/health", json={"boot_id": "boot-a", "pid": 10,
                                                    "mem": {"used_pct": 90.0, "rss_mb": 900, "limit_mb": 1000}})
    assert first.json() == {"ok": True, "restarts": before, "probable_oom": False}

    restarted = client.post("/api/worker/health", json={"boot_id": "boot-b", "pid": 11,
                                                        "mem": {"used_pct": 4.0, "oom_kills": 1}})
    body = restarted.json()
    assert body["restarts"] == before + 1
    assert body["probable_oom"] is True, "the previous boot sat at 90 % of its limit: a kill is the likely cause"

    row = store.list_activity(code="WORKER_RESTARTED")[0]
    assert row["level"] == "error"
    ctx = json.loads(row["context"])
    assert ctx["previous_boot"] == "boot-a" and ctx["new_boot"] == "boot-b"
    assert ctx["last_mem_pct"] == 90.0 and ctx["probable_oom"] is True
    assert "OOMKilled" in ctx["exit_hint"]

    oom = store.list_activity(code="OOM_KILL_DETECTED")[0]
    assert json.loads(oom["context"])["oom_kills"] == 1

    # the OOM row above is itself pressure evidence for the next two minutes; clear it to test the other hint
    with store.conn() as con:
        con.execute("DELETE FROM activity WHERE code IN "
                    "('OOM_KILL_DETECTED','MEMORY_PRESSURE','MEMORY_DRILL_STARTED')")
    quiet = client.post("/api/worker/health", json={"boot_id": "boot-c", "pid": 12,
                                                    "mem": {"used_pct": 5.0}}).json()
    assert quiet["restarts"] == before + 2
    assert quiet["probable_oom"] is False
    assert store.list_activity(code="WORKER_RESTARTED")[0]["level"] == "warn"

    health = client.get("/api/worker/health").json()
    assert health["boot_id"] == "boot-c" and health["alive"] is True
    assert health["restart_history"][-1]["previous_boot"] == "boot-b"
    assert health["thresholds"]["warn_pct"] == 85.0


def test_worker_health_is_honest_when_no_heartbeat_ever_arrived(api, monkeypatch):
    monkeypatch.setitem(api.mod.WORKER, "last_seen", 0.0)
    health = api.client.get("/api/worker/health").json()
    assert health["alive"] is False and health["last_seen_age_s"] is None


# ---------------------------------------------------------------------- SLO
def test_evaluate_slo_flags_every_rule_it_documents(api, monkeypatch):
    mod, client, store = api.mod, api.client, api.mod.store
    now = time.time()

    broken = _camera(client, "Down lane", "rtsp://10.0.0.21:8554/s")["id"]
    client.post(f"/api/cameras/{broken}/status", json={"state": "reconnecting", "last_frame_ts": now})

    slow = _camera(client, "Slow lane", "rtsp://10.0.0.22:8554/s")["id"]
    client.post(f"/api/cameras/{slow}/status",
                json={"state": "connected", "last_frame_ts": now - 3600, "infer_ms": 500.0})
    for _ in range(4):
        client.post("/api/activity", json={"level": "warn", "code": "CHANNEL_OPEN_FAILED",
                                           "message": "x", "camera_id": slow})

    silent = _camera(client, "Old silent", "rtsp://10.0.0.23:8554/s")["id"]
    with store.conn() as con:                                # registered ten minutes ago, never reported
        con.execute("UPDATE cameras SET created_at=? WHERE id=?", (now - 600, silent))

    store.add_event(_event(ts=now - 3600, camera_id=slow))
    monkeypatch.setitem(mod.WORKER, "last_seen", now - 30)
    monkeypatch.setitem(mod.WORKER, "mem", {"used_pct": 96.0, "rss_mb": 960, "limit_mb": 1000})
    monkeypatch.setitem(mod.WORKER, "restart_history",
                        [{"ts": now - 60, "probable_oom": True, "previous_boot": "boot-0",
                          "gap_s": 3.0, "peak_mem_pct": 92.0}])

    alerts = mod.evaluate_slo()
    codes = {a["code"] for a in alerts}
    assert {"ALERT_CHANNEL_DOWN", "ALERT_INFER_SLOW", "ALERT_CHANNEL_FLAPPING", "ALERT_WORKER_SILENT",
            "ALERT_MEMORY_PRESSURE", "ALERT_OOM_KILL", "ALERT_NO_EVENTS"} <= codes

    down = [a for a in alerts if a["code"] == "ALERT_CHANNEL_DOWN"]
    assert any(a["camera_id"] == broken and a["message"].endswith("channel reconnecting") for a in down)
    assert any(a["camera_id"] == slow and "no frame for 3600s" in a["message"] for a in down)
    assert any(a["camera_id"] == silent and "never analysed" in a["message"] for a in down)
    assert any(a["code"] == "ALERT_INFER_SLOW" and a["context"]["infer_ms"] == 500.0 for a in alerts)
    assert any(a["code"] == "ALERT_CHANNEL_FLAPPING" and a["context"]["open_failures_10m"] == 4
               for a in alerts)
    memory = [a for a in alerts if a["code"] == "ALERT_MEMORY_PRESSURE"][0]
    assert memory["severity"] == "critical"                  # 96 % is over the 95 % critical line
    assert any(a["code"] == "ALERT_OOM_KILL" and a["context"]["previous_boot"] == "boot-0" for a in alerts)
    assert any(a["code"] == "ALERT_NO_EVENTS" and a["context"]["quiet_min"] >= 59 for a in alerts)


def test_evaluate_slo_ignores_a_camera_registered_a_moment_ago(api):
    """A camera added a second ago has no status row yet: that is a start-up race, not an incident."""
    mod, client = api.mod, api.client
    fresh = _camera(client, "Just added", "rtsp://10.0.0.24:8554/s")["id"]
    assert not [a for a in mod.evaluate_slo() if a["camera_id"] == fresh]


def test_evaluate_slo_warns_before_it_is_critical(api, monkeypatch):
    mod = api.mod
    monkeypatch.setitem(mod.WORKER, "mem", {"used_pct": 86.0, "rss_mb": 860, "limit_mb": 1000})
    monkeypatch.setitem(mod.WORKER, "last_seen", time.time())
    memory = [a for a in mod.evaluate_slo() if a["code"] == "ALERT_MEMORY_PRESSURE"]
    assert memory and memory[0]["severity"] == "warning"


def test_alerts_endpoint_serves_the_same_rules(api):
    body = api.client.get("/api/alerts").json()
    assert body["thresholds"]["worker_silent_s"] == 15.0
    assert isinstance(body["active"], list)


# ------------------------------------------------------------------- metrics
def test_metrics_endpoint_exports_channels_the_worker_and_the_alert_count(api):
    client = api.client
    cam = _camera(client, "Metrics lane", "rtsp://10.0.0.30:8554/s")
    client.post(f"/api/cameras/{cam['id']}/status",
                json={"state": "connected", "last_frame_ts": time.time(), "fps": 24.0,
                      "infer_ms": 12.0, "restarts": 2, "uptime_start": time.time() - 60})
    client.post("/api/activity", json={"level": "debug", "code": "VERIFY_REJECT", "message": "r"})
    client.post("/api/worker/health", json={"boot_id": "boot-metrics", "mem": {"used_pct": 20.0}})

    r = client.get("/api/metrics")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    text = r.text
    assert f'b2_channel_up{{camera="{cam["id"]}"}} 1' in text
    assert f'b2_channel_read_fps{{camera="{cam["id"]}"}} 24.0' in text
    assert f'b2_channel_restarts_total{{camera="{cam["id"]}"}} 2' in text
    assert "b2_verify_rejects_15m 1" in text
    assert "b2_frame_drops_15m 0" in text
    assert "b2_worker_up 1" in text
    assert "b2_worker_memory_bytes 0.0" in text or "b2_worker_memory_bytes" in text
    assert "b2_worker_oom_kills_total" in text and "b2_worker_restarts_total" in text
    assert "b2_worker_memory_pct 20.0" in text
    events = [ln for ln in text.splitlines() if ln.startswith("b2_events_total ")]
    assert len(events) == 1 and int(events[0].split()[-1]) >= 0
    disk = [ln for ln in text.splitlines() if ln.startswith('b2_disk_used_pct{volume="out"}')]
    assert len(disk) == 1 and 0.0 <= float(disk[0].split()[-1]) <= 100.0
    assert "b2_alerts_active" in text
    # the API's own memory: the worker is the OOM risk, but the API is measured rather than assumed safe
    own = [ln for ln in text.splitlines() if ln.startswith("b2_api_memory_pct ")]
    assert len(own) == 1 and 0.0 <= float(own[0].split()[-1]) <= 100.0
    assert "b2_api_memory_bytes" in text and "b2_api_streams" in text


# --------------------------------------------------------------- media routes
def test_event_evidence_media_and_frame_routes(api):
    mod, client = api.mod, api.client
    cam = _camera(client, "Evidence lane", "rtsp://10.0.0.40:8554/s")
    created = client.post("/api/events", json=_event(camera_id=cam["id"], ts=time.time(),
                                                     snapshot_b64=__import__("base64").b64encode(JPEG).decode()))
    assert created.status_code == 201
    eid = created.json()["id"]

    evidence = client.get(f"/api/events/{eid}/evidence?window_s=60").json()
    assert evidence["event"]["id"] == eid
    assert evidence["snapshot_url"] == f"/api/events/{eid}/snapshot"
    assert evidence["clip_url"] is None
    assert evidence["camera_frame_url"] == f"/api/cameras/{cam['id']}/frame.jpg"

    snap = client.get(f"/api/events/{eid}/snapshot")
    assert snap.status_code == 200 and snap.headers["content-type"] == "image/jpeg"
    assert snap.content.startswith(b"\xff\xd8")

    assert client.get(f"/api/events/{eid}/clip").status_code == 404
    assert client.get(f"/api/events/{'0' * 32}/evidence").status_code == 404
    assert client.get(f"/api/events/{'0' * 32}/snapshot").status_code == 404
    assert client.get("/api/events/not-a-uuid/snapshot").status_code == 422

    frame = client.get(f"/api/cameras/{cam['id']}/frame.jpg")
    assert frame.status_code == 204                          # no analysed frame yet: honest, not a 404
    (mod.FRAME_DIR / f"{cam['id']}.jpg").write_bytes(JPEG)
    frame = client.get(f"/api/cameras/{cam['id']}/frame.jpg")
    assert frame.status_code == 200 and frame.content == JPEG


def test_event_and_activity_filters_actually_filter(api):
    client, store = api.client, api.mod.store
    cam = _camera(client, "Filter lane", "rtsp://10.0.0.41:8554/s")["id"]
    store.add_event(_event(camera_id=cam, event_type="dwell", object_class="car", ts=time.time() - 5))
    store.add_activity("error", "worker", "FILTER_ME", "boom", cam)

    by_cam = client.get(f"/api/events?camera_id={cam}").json()
    assert by_cam and all(e["camera_id"] == cam for e in by_cam)
    by_type = client.get("/api/events?event_type=dwell").json()
    assert by_type and all(e["event_type"] == "dwell" for e in by_type)
    assert client.get("/api/events?limit=1").json()[0]["ts"] >= 0

    rows = client.get(f"/api/activity?level=error&component=worker&camera_id={cam}&code=FILTER_ME").json()
    assert len(rows) == 1 and rows[0]["message"] == "boom"
    stats = client.get("/api/events/stats").json()
    assert stats["by_type"]["dwell"] >= 1 and stats["by_class"]["car"] >= 1


def test_zone_crud_through_the_api(api):
    client = api.client
    cam = _camera(client, "Zone lane", "rtsp://10.0.0.42:8554/s")["id"]
    assert client.post("/api/zones", json={"camera_id": "nope", "name": "z", "rect": [0, 0, 1, 1]}).status_code == 404
    created = client.post("/api/zones", json={"camera_id": cam, "name": "half", "rect": [0.0, 0.5, 1.0, 1.0]})
    assert created.status_code == 201
    zone = created.json()
    assert zone["polygon"] == [[0.0, 0.5], [1.0, 0.5], [1.0, 1.0], [0.0, 1.0]]
    listed = client.get(f"/api/zones?camera_id={cam}").json()
    assert [z["id"] for z in listed] == [zone["id"]]
    assert client.delete(f"/api/zones/{zone['id']}").status_code == 204
    assert client.delete(f"/api/zones/{zone['id']}").status_code == 404
    assert client.patch("/api/cameras/nope", json={"every_n": 2}).status_code == 404


# ------------------------------------------------------------------- outbox
def test_the_notify_outbox_round_trip_through_the_api(api):
    mod, client = api.mod, api.client
    cam = _camera(client, "Notify lane", "rtsp://10.0.0.50:8554/s")["id"]
    eid = client.post("/api/events", json=_event(camera_id=cam, zone_id="z-notify", ts=time.time())).json()["id"]

    pending = client.get("/api/notify/pending").json()
    item = [i for i in pending["items"] if json.loads(i["payload"])["event_id"] == eid][0]
    assert item["state"] == "pending" and item["attempts"] == 0

    retry = client.post("/api/notify/result", json={"id": item["id"], "ok": False,
                                                    "error": "http 500: busy", "retry_in": 5})
    assert retry.status_code == 200 and retry.json()["attempts"] == 1
    assert retry.json()["state"] == "pending"
    assert mod.store.list_activity(code="NOTIFY_RETRY")[0]["level"] == "warn"

    dead = client.post("/api/notify/result", json={"id": item["id"], "ok": False,
                                                   "error": "fatal 401: invalid_token", "state": "dead"})
    assert dead.json()["state"] == "dead" and dead.json()["attempts"] == 2

    sent_event = client.post("/api/events", json=_event(camera_id=cam, zone_id="z-notify-2",
                                                        ts=time.time())).json()["id"]
    sent_item = [i for i in client.get("/api/notify/pending").json()["items"]
                 if json.loads(i["payload"])["event_id"] == sent_event][0]
    assert client.post("/api/notify/result", json={"id": sent_item["id"], "ok": True}).json()["state"] == "sent"
    assert mod.store.list_activity(code="NOTIFY_SENT")

    assert client.post("/api/notify/result", json={"id": "unknown-id", "ok": True}).status_code == 404
    stats = client.get("/api/notify/stats").json()
    assert stats["by_state"]["dead"] >= 1 and stats["last_24h"] >= 1


# ------------------------------------------------- system, bundle, websocket
def test_debug_bundle_system_and_liveness(api):
    client = api.client
    bundle = client.get("/api/debug/bundle?activity_limit=5").json()
    assert bundle["runtime"]["python"].startswith("3.")
    assert bundle["runtime"]["onnxruntime"] and bundle["runtime"]["opencv"]
    assert bundle["counts"]["cameras"] >= 1
    assert len(bundle["activity_tail"]) <= 5
    assert bundle["worker"]["boot_id"]
    assert "rtsp" in bundle["cameras"][0]

    system = client.get("/api/system").json()
    assert system["mem_total_mb"] > 0 and system["cpu_count"] >= 1
    assert 0.0 <= system["mem_used_pct"] <= 100.0

    health = client.get("/healthz").json()
    assert health["ok"] is True
    assert health["cameras"] == len(client.get("/api/cameras").json())
    assert client.get("/favicon.ico").status_code == 204

    summary = client.get("/api/activity/summary?window_s=1").json()
    assert summary["window_s"] == 60.0                       # clamped to the documented minimum
    assert "by_level" in summary and "last_warning" in summary


def test_the_websocket_greets_a_client_and_pushes_a_warning(api):
    client = api.client
    with client.websocket_connect("/ws/events") as ws:
        hello = ws.receive_json()
        assert hello["type"] == "hello" and hello["ts"] > 0
        client.post("/api/activity", json={"level": "warn", "code": "WS_TEST", "message": "pushed"})
        pushed = ws.receive_json()
        assert pushed["type"] == "activity" and pushed["code"] == "WS_TEST"
    assert api.client.get("/healthz").json()["ws_clients"] == 0


def test_api_reports_its_own_memory_and_open_streams(api, monkeypatch):
    """The API is not the OOM risk the worker is, but "cannot happen" is an assumption: every console tile is an
    open MJPEG generator. So the number is published, and the stream count that explains it goes with it."""
    mod, client = api.mod, api.client

    monkeypatch.setattr(mod, "_self_memory", lambda: {"used_pct": 91.5, "rss_mb": 200.0, "limit_mb": 1024.0})
    monkeypatch.setattr(mod, "STREAMS", {"cam1:1", "cam1:2", "cam2:3"})

    text = client.get("/api/metrics").text
    assert "b2_api_memory_pct 91.5" in text
    assert "b2_api_streams 3" in text
    assert client.get("/healthz").json()["streams"] == 3

    # 91.5 % is above the warning step, so the same code the Prometheus rule uses must appear in /api/alerts
    codes = {a["code"]: a for a in client.get("/api/alerts").json()["active"]}
    assert "ALERT_API_MEMORY_PRESSURE" in codes
    assert codes["ALERT_API_MEMORY_PRESSURE"]["severity"] == "warning"
    assert codes["ALERT_API_MEMORY_PRESSURE"]["context"]["streams"] == 3

    monkeypatch.setattr(mod, "_self_memory", lambda: {"used_pct": 97.0, "rss_mb": 900.0, "limit_mb": 1024.0})
    codes = {a["code"]: a for a in client.get("/api/alerts").json()["active"]}
    assert codes["ALERT_API_MEMORY_PRESSURE"]["severity"] == "critical"
