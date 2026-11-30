"""The event endpoint is the one route a misbehaving client can hurt, so its refusals are tested.

Each case below was a real 500 before it was a test: a snapshot that is not base64, one that is base64 but
not a JPEG, and one larger than the cap.
"""

from __future__ import annotations

import base64
import importlib
import os
import sys
import pathlib

import pytest
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
JPEG = base64.b64encode(b"\xff\xd8\xff\xe0" + b"0" * 64).decode()


@pytest.fixture(scope="module")
def client(tmp_path_factory, fresh_modules):
    tmp = tmp_path_factory.mktemp("ingest")
    os.environ.update({
        "DB_PATH": str(tmp / "ingest.db"),
        "OUT_DIR": str(tmp),
        "WEB_DIR": str(ROOT / "app" / "web"),
        "API_TOKEN": "",
        "SLO_WATCH_S": "3600",
        "MAX_SNAPSHOT_BYTES": "256",
    })
    sys.path.insert(0, str(ROOT / "app"))
    fresh_modules()                     # `b2.api` caches DB_PATH/OUT_DIR at import: re-import for this tmp dir
    mod = importlib.import_module("b2.api")
    with TestClient(mod.app) as c:
        yield c


def _event(**over) -> dict:
    base = {"ts": 1_700_000_000.0, "type": "intrusion", "camera_id": "cam-x", "event_type": "enter",
            "object_class": "person", "zone_id": "zone-x", "confidence": 0.8, "frame_no": 1,
            "track_id": 7, "decision": "enter", "evidence": {"reasons": ["centre_in_zone"]}}
    base.update(over)
    return base


def test_valid_event_with_snapshot_is_stored(client):
    r = client.post("/api/events", json=_event(snapshot_b64=JPEG))
    assert r.status_code == 201, r.text
    eid = r.json()["id"]
    assert r.json()["snapshot"] == f"snap/{eid}.jpg"
    assert client.get(f"/api/events/{eid}/snapshot").status_code == 200


def test_snapshot_that_is_not_base64_is_a_400_not_a_500(client):
    r = client.post("/api/events", json=_event(snapshot_b64="AAAAA"))
    assert r.status_code == 400
    assert "base64" in r.json()["detail"]


def test_snapshot_that_is_base64_but_not_jpeg_is_a_400(client):
    r = client.post("/api/events", json=_event(snapshot_b64=base64.b64encode(b"not-a-jpeg").decode()))
    assert r.status_code == 400
    assert "JPEG" in r.json()["detail"]


def test_oversized_snapshot_is_a_413(client):
    big = base64.b64encode(b"\xff\xd8" + b"0" * 4096).decode()
    assert client.post("/api/events", json=_event(snapshot_b64=big)).status_code == 413


def test_event_without_a_snapshot_is_allowed(client):
    r = client.post("/api/events", json=_event())
    assert r.status_code == 201
    assert r.json()["snapshot"] is None


def test_event_missing_a_required_field_is_rejected(client):
    payload = _event()
    payload.pop("track_id")
    r = client.post("/api/events", json=payload)
    assert r.status_code == 422
    assert any(e["loc"][-1] == "track_id" for e in r.json()["detail"])


def test_unknown_event_metadata_is_not_stored(client):
    """A client cannot point an event at a file of its choosing: `snapshot` is not an input field."""
    r = client.post("/api/events", json=_event(snapshot="snap/../../etc/passwd"))
    assert r.status_code == 201
    assert r.json()["snapshot"] is None


def test_out_of_range_integer_is_a_422_not_a_500(client):
    """SQLite INTEGER is 64-bit; a JavaScript-sized 2**63 used to crash the insert."""
    r = client.post("/api/events", json=_event(track_id=2**63))
    assert r.status_code == 422


def test_confidence_outside_zero_to_one_is_rejected(client):
    assert client.post("/api/events", json=_event(confidence=1.5)).status_code == 422


def test_event_carries_the_mandatory_type_field(client):
    """The brief's `type` is mandatory; the default exists so an old worker keeps working, not so it can vary."""
    r = client.post("/api/events", json=_event())
    assert r.status_code == 201
    assert r.json()["type"] == "intrusion"
    stored = client.get("/api/events?limit=1").json()[0]
    assert stored["type"] == "intrusion"


def test_event_type_cannot_be_something_else(client):
    assert client.post("/api/events", json=_event(type="theft")).status_code == 422


def test_the_timestamp_is_also_given_as_the_millisecond_integer(client):
    """The contract asks for `ts` in milliseconds. The code sorts and filters on float seconds, so the response
    carries both instead of one unit that every consumer has to guess — and `ts_ms` has to be the integer form
    of the same instant, not a second reading of the clock."""
    r = client.post("/api/events", json=_event())
    assert r.status_code == 201, r.text
    stored = client.get("/api/events?limit=1").json()[0]
    assert isinstance(stored["ts_ms"], int) and not isinstance(stored["ts_ms"], bool)
    assert stored["ts_ms"] == round(stored["ts"] * 1000)
    # the evidence bundle embeds the same event, so the two readers cannot drift apart
    one = client.get(f"/api/events/{stored['id']}/evidence").json()["event"]
    assert one["ts_ms"] == stored["ts_ms"]
