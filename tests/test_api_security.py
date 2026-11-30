"""The two reads a client can turn against the service: the clip path it sends, and the camera URL it gets.

Both used to trust a field because our own worker produced it -- the clip name was joined straight onto the
output directory and served with FileResponse, and the registry handed every caller the RTSP password in
clear. These tests pin the boundary at both ends of the pipe.
"""

from __future__ import annotations

import importlib
import os
import pathlib
import sys

import pytest
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
CREDS = "rtsp://operator:s3cretpw@10.0.0.11:8554/Streaming/Channels/101"
CLEAN = "rtsp://10.0.0.11:8554/Streaming/Channels/101"


def _purge() -> None:
    """The app reads its paths at import time, so each module that wants its own temp dir re-imports it."""
    for mod in [m for m in sys.modules if m == "b2" or m.startswith("b2.")]:
        del sys.modules[mod]


@pytest.fixture(scope="module")
def api(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("security")
    os.environ.update({
        "DB_PATH": str(tmp / "security.db"),
        "OUT_DIR": str(tmp),
        "WEB_DIR": str(ROOT / "app" / "web"),
        "API_TOKEN": "",
        "SLO_WATCH_S": "3600",
    })
    sys.path.insert(0, str(ROOT / "app"))
    _purge()
    mod = importlib.import_module("b2.api")
    (tmp / "clips").mkdir(parents=True, exist_ok=True)
    with TestClient(mod.app) as client:
        yield mod, client
    _purge()


def _event(**over) -> dict:
    base = {"ts": 1_700_000_000.0, "type": "intrusion", "camera_id": "cam-sec", "event_type": "enter",
            "object_class": "person", "zone_id": "zone-sec", "confidence": 0.8, "frame_no": 1,
            "track_id": 3, "decision": "enter", "evidence": {"reasons": ["centre_in_zone"]}}
    base.update(over)
    return base


# ------------------------------------------------------------------ C1: the clip path
@pytest.mark.parametrize("hostile", [
    "../../etc/passwd",                 # two hops out of /out
    "../../proc/self/environ",          # the process environment, which holds API_TOKEN
    "/etc/passwd",                      # absolute: (OUT / "/etc/passwd") is "/etc/passwd"
    "clips/../../etc/passwd",           # right prefix, still a climb
    "clips/../../srv/web/app.js",
    "clips/sub/dir.mp4",                # a slash cannot be part of a name
    "clips/bad name.mp4",               # nor can a space
    "evil.mp4",                         # a bare name is not the shape the worker writes
])
def test_a_clip_the_client_sends_is_never_stored(api, hostile):
    """Ingest drops the value instead of storing it: the row is written, the path is not."""
    _, client = api
    r = client.post("/api/events", json=_event(clip=hostile))
    assert r.status_code == 201, r.text
    assert r.json()["clip"] is None
    assert client.get(f"/api/events/{r.json()['id']}/clip").status_code == 404


def test_a_row_that_predates_the_ingest_check_is_not_served(api):
    """The read path checks containment itself, so an old row is not a way back to the old behaviour."""
    mod, client = api
    eid = "a" * 32
    mod.store.add_event(_event(ts=1_700_000_001.0, clip="../../etc/passwd"), event_id=eid)
    assert client.get(f"/api/events/{eid}/clip").status_code == 404
    assert client.get(f"/api/events/{eid}/evidence").status_code == 200


def test_the_clip_the_worker_writes_is_still_served(api):
    """The gate must not cost the feature: `<ts>.<ms>-<camera>-<track>.mp4` has a dot and must survive."""
    mod, client = api
    name = "1700000000.123-abcdef12-7.mp4"
    payload = b"\x00\x00\x00\x18ftypmp42"
    (mod.CLIPS_DIR / name).write_bytes(payload)
    r = client.post("/api/events", json=_event(clip=f"clips/{name}"))
    assert r.status_code == 201, r.text
    assert r.json()["clip"] == f"clips/{name}"
    got = client.get(f"/api/events/{r.json()['id']}/clip")
    assert got.status_code == 200
    assert got.content == payload


# ------------------------------------------------------- C2: the camera URL on the way out
def test_read_endpoints_never_return_the_camera_password(api):
    _, client = api
    cid = client.post("/api/cameras", json={"name": "Gate 1", "rtsp_url": CREDS}).json()["id"]

    listing = client.get("/api/cameras")
    assert listing.status_code == 200
    assert "s3cretpw" not in listing.text
    cam = [c for c in listing.json() if c["id"] == cid][0]
    assert cam["rtsp_url"] == CLEAN                     # scheme, host, port and path kept

    one = client.get(f"/api/cameras/{cid}")
    assert one.json()["rtsp_url"] == CLEAN
    assert "s3cretpw" not in one.text

    bundle = client.get("/api/debug/bundle")            # the other path that used to scrub on its own
    assert "s3cretpw" not in bundle.text


def test_camera_write_responses_are_redacted_too(api):
    """A write response echoes the row, and with API_TOKEN empty the write itself is open: no free credential."""
    _, client = api
    created = client.post("/api/cameras", json={"name": "Gate 2", "rtsp_url": CREDS}).json()
    assert created["rtsp_url"] == CLEAN
    patched = client.patch(f"/api/cameras/{created['id']}", json={"target_fps": 6}).json()
    assert patched["rtsp_url"] == CLEAN
    assert "s3cretpw" not in str(created) + str(patched)


def test_the_worker_plan_still_carries_the_real_url(api):
    """Redaction is a response-layer rule: detection has to open the camera with its credentials."""
    _, client = api
    plan = client.get("/api/plan")
    assert plan.status_code == 200
    assert any(c["rtsp_url"] == CREDS for c in plan.json())
    assert any(c["rtsp_url"] == CREDS for c in client.get("/api/plan").json())


def test_the_plan_is_gated_once_a_token_is_set(api, monkeypatch):
    """The one read that carries credentials is the one read that closes when the operator sets a token."""
    mod, client = api
    monkeypatch.setattr(mod, "API_TOKEN", "round-robin")
    assert client.get("/api/plan").status_code == 401
    assert client.get("/api/plan", headers={"X-API-Key": "round-robin"}).status_code == 200


def test_a_symlink_planted_in_the_clip_directory_cannot_escape_it(api):
    """The name can be perfect and the file still be a link out of the volume: `/out/clips` is a mounted path, and
    a name check alone cannot see where the inode lives. Containment is checked on the resolved path, so a link
    to /etc/passwd is a 404 — dropping that check would serve it with a 200 and a plausible filename."""
    mod, client = api
    name = "1700000000.456-abcdef12-9.mp4"
    link = mod.CLIPS_DIR / name
    link.symlink_to("/etc/passwd")
    try:
        assert client.get(f"/api/events/{'b' * 32}/clip").status_code == 404
        eid = "c" * 32
        mod.store.add_event(_event(ts=1_700_000_002.0, clip=f"clips/{name}"), event_id=eid)
        got = client.get(f"/api/events/{eid}/clip")
        assert got.status_code == 404, "a symlink out of the clip directory was served"
        assert b"root:" not in got.content
    finally:
        link.unlink(missing_ok=True)
