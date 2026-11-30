"""The auth middleware, which had no test at all: every write was reachable because nobody asserted otherwise.

`API_TOKEN` is optional (an empty value disables auth for a demo box on a closed network), so the rules only
exist when an operator sets it. These tests pin both sides of that switch: writes need the key, reads stay
open by design, and `/api/plan` — the only read that carries camera credentials — closes with the rest.
"""
from __future__ import annotations

import pytest

KEY = {"X-API-Key": "round-robin"}
CAMERA = {"name": "Gate", "rtsp_url": "rtsp://operator:s3cret@10.0.0.11:8554/Streaming/Channels/101"}


@pytest.fixture
def locked(api, monkeypatch):
    """Turn the token on for one test; monkeypatch restores the module to its open state afterwards."""
    monkeypatch.setattr(api.mod, "API_TOKEN", "round-robin")
    return api


def test_a_write_without_the_key_is_a_401_and_with_it_succeeds(locked):
    client = locked.client
    denied = client.post("/api/cameras", json=CAMERA)
    assert denied.status_code == 401
    assert denied.json()["detail"] == "missing or wrong X-API-Key"
    assert client.post("/api/cameras", json=CAMERA, headers={"X-API-Key": "guess"}).status_code == 401

    created = client.post("/api/cameras", json=CAMERA, headers=KEY)
    assert created.status_code == 201
    assert created.json()["name"] == "Gate"
    assert "s3cret" not in created.text                     # the write response is redacted as well
    cid = created.json()["id"]

    assert client.patch(f"/api/cameras/{cid}", json={"every_n": 5}).status_code == 401
    patched = client.patch(f"/api/cameras/{cid}", json={"every_n": 5}, headers=KEY)
    assert patched.status_code == 200 and patched.json()["every_n"] == 5

    assert client.delete(f"/api/cameras/{cid}").status_code == 401
    assert client.delete(f"/api/cameras/{cid}", headers=KEY).status_code == 204
    assert client.get(f"/api/cameras/{cid}").status_code == 404


def test_reads_stay_open_when_the_token_is_set(locked):
    client = locked.client
    for path in ("/api/cameras", "/api/zones", "/api/events", "/api/activity", "/healthz", "/api/metrics"):
        assert client.get(path).status_code == 200, path
    assert client.get("/api/plan").status_code == 401        # the one read with credentials in it
    assert client.get("/api/plan", headers=KEY).status_code == 200


def test_machine_calls_carry_the_same_key_as_every_other_write(locked):
    """`/api/events`, `/api/activity` and `/api/cameras/{id}/status` are the worker's write path.

    They are machine calls, not anonymous ones: compose hands the worker the same `API_TOKEN`, so they are
    gated exactly like an operator's write. This pins today's behaviour so that relaxing it has to be a
    deliberate change with a test to match.
    """
    client = locked.client
    assert client.post("/api/activity", json={"level": "info", "code": "X", "message": "m"}).status_code == 401
    assert client.post("/api/activity", json={"level": "info", "code": "X", "message": "m"},
                       headers=KEY).status_code == 201

    cid = client.post("/api/cameras", json=CAMERA, headers=KEY).json()["id"]
    assert client.post(f"/api/cameras/{cid}/status", json={"state": "connected"}).status_code == 401
    assert client.post(f"/api/cameras/{cid}/status", json={"state": "connected"},
                       headers=KEY).status_code == 200

    event = {"ts": 1_700_000_000.0, "camera_id": cid, "event_type": "enter", "object_class": "person",
             "confidence": 0.8, "frame_no": 1, "track_id": 1, "decision": "enter", "evidence": {}}
    assert client.post("/api/events", json=event).status_code == 401
    assert client.post("/api/events", json=event, headers=KEY).status_code == 201


def test_without_a_token_the_write_is_open_by_design(api, monkeypatch):
    monkeypatch.setattr(api.mod, "API_TOKEN", "")
    created = api.client.post("/api/cameras", json={"name": "Gate 2", "rtsp_url": "rtsp://10.0.0.12:8554/s"})
    assert created.status_code == 201
