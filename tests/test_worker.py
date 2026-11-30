"""The worker loop — the process that was 0 % covered because nothing imported it.

The worker runs inside the detection container with an ONNX model, real cameras and the control-plane API.
A test cannot carry any of those, so exactly three boundaries are faked: the model (`Detector`), the camera
(`cv2.VideoCapture`/`VideoWriter`) and HTTP (`httpx.Client`). The engine, the plan sync, the stride gate,
the clip writer and the heartbeat code are the real ones.
"""
from __future__ import annotations

import importlib
import json
import os
import pathlib
import time
from types import SimpleNamespace

import numpy as np
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
FRAME = np.zeros((360, 640, 3), np.uint8)

CAM = {"id": "cam-1", "name": "Gate", "rtsp_url": "rtsp://10.0.0.1:8554/s", "every_n": 3, "enabled": 1}
ZONE = {"id": "z1", "camera_id": "cam-1", "name": "lane",
        "polygon": [[0.0, 0.5], [1.0, 0.5], [1.0, 1.0], [0.0, 1.0]],
        "min_frames": 1, "dwell_s": 3.0, "cooldown_s": 8.0}
# 640x360 frames: the anchor is the bottom-centre of the box, i.e. (0.234, 0.833) for this one -> inside ZONE
BOX_IN_ZONE = (100, 200, 200, 300)
BOX_OUTSIDE = (100, 10, 200, 60)


class FakeResponse:
    def __init__(self, payload: object) -> None:
        self._payload = payload

    def json(self):
        return self._payload


class FakeClient:
    def __init__(self) -> None:
        self.plan: list[dict] = []
        self.zones: dict[str, list[dict]] = {}
        self.fail_events = False
        self.gets: list[tuple] = []
        self.posts: list[tuple[str, dict]] = []

    def get(self, url, params=None, **kw):
        self.gets.append((url, params))
        if url.endswith("/api/plan"):
            return FakeResponse(self.plan)
        if url.endswith("/api/zones"):
            return FakeResponse(self.zones.get((params or {}).get("camera_id"), []))
        raise AssertionError(f"unexpected GET {url}")

    def post(self, url, json=None, **kw):
        self.posts.append((url, json or {}))
        if self.fail_events and url.endswith("/api/events"):
            raise RuntimeError("api unreachable")
        return FakeResponse({"ok": True})

    def activity_codes(self) -> list[str]:
        return [body.get("code") for url, body in self.posts if url.endswith("/api/activity")]

    def jsons(self, suffix: str) -> list[dict]:
        return [body for url, body in self.posts if url.endswith(suffix)]


class FakeDetector:
    def __init__(self, *a, **k):
        self.calls = 0
        self.results: list = []

    def __call__(self, frame):
        self.calls += 1
        return list(self.results)


class _Queue:
    def __init__(self) -> None:
        self.maxsize = 200
        self.is_full = False

    def full(self) -> bool:
        return self.is_full


class RecordingWriter:
    """SnapshotWriter without the thread, so `step()` can be asserted synchronously."""

    def __init__(self, client):
        self.client = client
        self.items: list[tuple] = []
        self.q = _Queue()

    def start(self) -> None:
        pass

    def submit(self, frame, base, clip_frames=None) -> None:
        self.items.append((frame, base, clip_frames))


class SilentReader:
    def __init__(self, ch):
        self.ch = ch
        self.started = False

    def start(self) -> None:
        self.started = True


@pytest.fixture(scope="module")
def worker(tmp_path_factory, fresh_modules):
    tmp = tmp_path_factory.mktemp("worker")
    os.environ.update({"OUT_DIR": str(tmp), "API_BASE": "http://api.test", "API_TOKEN": ""})
    fresh_modules()
    mod = importlib.import_module("b2.worker")
    (tmp / "live").mkdir(parents=True, exist_ok=True)
    (tmp / "clips").mkdir(parents=True, exist_ok=True)
    return mod


@pytest.fixture
def engine(worker, monkeypatch):
    client = FakeClient()
    monkeypatch.setattr(worker, "Detector", FakeDetector)
    monkeypatch.setattr(worker, "SnapshotWriter", RecordingWriter)
    monkeypatch.setattr(worker, "Reader", SilentReader)
    monkeypatch.setattr(worker.httpx, "Client", lambda *a, **k: client)
    eng = worker.Engine()
    return SimpleNamespace(worker=worker, engine=eng, client=client,
                           detect=importlib.import_module("b2.detect"))


def _plan(engine, zones=None) -> None:
    engine.client.plan = [CAM]
    engine.client.zones = {"cam-1": zones if zones is not None else []}
    engine.engine.sync_plan()


# --------------------------------------------------------------- plan sync
def test_sync_plan_twice_keeps_the_state_machine(engine):
    """A poll that changes nothing must not reset the zone engine (worker.py:282 used to rebuild it every 5 s).

    Rebuilding threw away `_last_seen` and `_occupancy`: the cooldown stopped working one poll after it
    started, so a busy lane re-alerted every five seconds.
    """
    eng = engine.engine
    _plan(engine, [ZONE])
    first = eng.engines["cam-1"]
    reader = eng.readers["cam-1"]
    assert reader.started is True                          # the reader was started exactly once

    tr = eng.trackers["cam-1"].update(
        [engine.detect.Detection(BOX_IN_ZONE, "person", 0.9)], 100.0)[0]
    tr.hits = 5
    assert [e.event_type for e in first.evaluate([tr], 640, 360, 100.0, 1)] == ["enter"]

    eng.sync_plan()                                        # the next poll, same plan
    assert eng.engines["cam-1"] is first, "the plan did not change, so the state machine must be the same"
    assert eng.readers["cam-1"] is reader                  # and the channel was not restarted either
    assert [e.event_type for e in first.evaluate([tr], 640, 360, 103.5, 2)] == ["dwell"]

    tr.box = BOX_OUTSIDE
    assert [e.event_type for e in first.evaluate([tr], 640, 360, 104.0, 3)] == ["exit"]
    tr.box = BOX_IN_ZONE
    assert first.evaluate([tr], 640, 360, 104.5, 4) == []  # cooldown survived the poll: no duplicate enter


def test_sync_plan_rebuilds_only_when_the_zones_change(engine):
    eng = engine.engine
    _plan(engine, [ZONE])
    first = eng.engines["cam-1"]
    moved = dict(ZONE, polygon=[[0.0, 0.0], [1.0, 0.0], [1.0, 0.4], [0.0, 0.4]])
    _plan(engine, [moved])
    assert eng.engines["cam-1"] is not first
    assert eng.engines["cam-1"].zones[0].polygon[1] == (1.0, 0.0)


def test_sync_plan_reloads_a_camera_whose_url_changed_and_removes_it_afterwards(engine):
    eng = engine.engine
    _plan(engine, [ZONE])
    old = eng.channels["cam-1"]
    engine.client.plan = [dict(CAM, rtsp_url="rtsp://10.0.0.9:8554/s")]
    eng.sync_plan()
    assert old.stop is True                                 # the old channel was told to stop
    assert eng.channels["cam-1"] is not old
    assert "CAMERA_RELOADED" in engine.client.activity_codes()

    engine.client.plan = []
    eng.sync_plan()
    assert eng.channels == {} and eng.trackers == {} and eng.engines == {}
    assert "CAMERA_REMOVED" in engine.client.activity_codes()


def test_sync_plan_survives_an_unreachable_api(engine):
    def boom(*a, **k):
        raise RuntimeError("api down")

    engine.client.get = boom
    engine.engine.sync_plan()                              # no exception, the loop keeps going
    assert engine.engine.channels == {}


def test_fetch_plan_skips_disabled_cameras(engine):
    engine.client.plan = [CAM, dict(CAM, id="cam-2", enabled=0)]
    engine.client.zones = {"cam-1": [ZONE]}
    plan = engine.worker.fetch_plan(engine.client)
    assert [p["camera"]["id"] for p in plan] == ["cam-1"]
    assert len(engine.client.gets) == 2                    # plan + the zones of the enabled camera only


# ------------------------------------------------------------------- stride
def test_step_honours_every_n_and_reports_a_large_frame_drop(engine):
    eng, client = engine.engine, engine.client
    _plan(engine)
    ch = eng.channels["cam-1"]
    results = []
    for frame_no in range(1, 7):
        ch.latest, ch.frame_no, ch.seq = FRAME, frame_no, frame_no
        results.append(eng.step("cam-1") is not None)
    assert results == [False, False, True, False, False, True]
    assert eng.detector.calls == 2, "every_n=3 means one inference per three frames, not three"

    eng.seen["cam-1"] = 10
    ch.frame_no, ch.seq = 3, 45                            # 34 frames arrived while inference was busy
    eng.step("cam-1")
    assert "FRAME_DROP" in client.activity_codes()
    drop = [b for b in client.jsons("/api/activity") if b["code"] == "FRAME_DROP"][0]
    assert drop["context"]["skipped"] == 34


def test_step_does_nothing_without_a_new_frame(engine):
    eng = engine.engine
    _plan(engine)
    assert eng.step("cam-1") is None                        # no frame yet
    eng.channels["cam-1"].latest = FRAME
    eng.channels["cam-1"].seq = 4
    assert eng.step("cam-1") is not None                    # frame_no 0 satisfies `frame_no % every_n == 0`
    eng.seen["cam-1"] = 4
    assert eng.step("cam-1") is None                         # same seq: nothing new to analyse


# ------------------------------------------------------- events and evidence
def test_step_posts_an_accepted_enter_with_a_clip_and_the_decision_field(engine):
    w, eng = engine.worker, engine.engine
    _plan(engine, [dict(ZONE, min_frames=3, dwell_s=0.0)])
    eng.channels["cam-1"].every_n = 1                      # stride is tested separately
    eng.detector.results = [engine.detect.Detection(BOX_IN_ZONE, "person", 0.9)]
    ch = eng.channels["cam-1"]
    for frame_no in range(1, 4):                            # hits reach 3 on the third frame
        ch.latest, ch.frame_no, ch.seq = FRAME, frame_no, frame_no
        eng.step("cam-1")
    assert len(eng.writer.items) == 1                       # enter, verified (3 hits, 3 frames inside)
    ch.latest, ch.frame_no, ch.seq = FRAME, 4, 4
    eng.step("cam-1")
    assert len(eng.writer.items) == 2                       # and exactly one dwell
    annotated, payload, clip_frames = eng.writer.items[0]
    assert payload["event_type"] == "enter" and payload["decision"] == "enter"
    assert eng.writer.items[1][1]["event_type"] == "dwell"
    assert payload["type"] == "intrusion" and payload["object_class"] == "person"
    assert payload["evidence"]["score"] >= 0.7 and payload["evidence"]["bbox"]
    assert payload["evidence"]["reasons"]
    assert annotated.shape == (288, w.CLIP_WIDTH, 3)        # annotated view is scaled to CLIP_WIDTH
    assert len(clip_frames) >= 3                            # the clip buffer travels with the event

    eng.writer.q.is_full = True                             # a backlog must be reported, not hidden
    eng.trackers["cam-1"].tracks[1].dwell_sent = False      # one more accepted event to submit
    ch.latest, ch.frame_no, ch.seq = FRAME, 5, 5
    eng.step("cam-1")
    assert "SNAPSHOT_QUEUE_FULL" in engine.client.activity_codes()


def test_step_rejects_a_event_that_cannot_be_verified(engine):
    eng = engine.engine
    _plan(engine, [dict(ZONE, min_frames=1, dwell_s=30.0)])
    eng.channels["cam-1"].every_n = 1
    eng.detector.results = [engine.detect.Detection(BOX_IN_ZONE, "person", 0.9)]
    ch = eng.channels["cam-1"]
    ch.latest, ch.frame_no, ch.seq = FRAME, 1, 1
    eng.step("cam-1")                                       # a track seen once is a flicker
    assert eng.writer.items == []
    assert engine.client.jsons("/api/events") == []


def test_step_throttles_the_live_frame_writes(engine, monkeypatch):
    w, eng = engine.worker, engine.engine
    _plan(engine)
    ch = eng.channels["cam-1"]
    ch.latest, ch.frame_no, ch.seq = FRAME, 3, 3
    eng.step("cam-1")
    live = list(pathlib.Path(w.LIVE_DIR).glob("cam-1.jpg"))
    assert len(live) == 1 and live[0].stat().st_size > 0    # a real JPEG, written atomically
    ch.latest, ch.frame_no, ch.seq = FRAME, 6, 6
    eng.step("cam-1")
    assert len(list(pathlib.Path(w.LIVE_DIR).glob("*.tmp"))) == 0


# ------------------------------------------------------------ clip writer
def test_snapshot_writer_writes_the_clip_name_the_reader_will_serve(worker, monkeypatch):
    posts = []

    class Client:
        def post(self, url, json=None, **kw):
            posts.append((url, json))
            return FakeResponse({"ok": True})

    class Buf:
        def tobytes(self):
            return b"\xff\xd8jpeg"

    recorded: dict = {}

    class Writer:
        def __init__(self, path, fourcc, fps, size):
            recorded["path"], recorded["fps"], recorded["size"] = path, fps, size
            self.frames = recorded["frames"] = []

        def isOpened(self):
            return True

        def write(self, frame):
            self.frames.append(frame)

        def release(self):
            recorded["released"] = True

    monkeypatch.setattr(worker.cv2, "imencode", lambda ext, frame, params: (True, Buf()))
    monkeypatch.setattr(worker.cv2, "VideoWriter", Writer)
    w = worker.SnapshotWriter(Client())
    w.start()
    base = {"ts": 1_700_000_000.0, "camera_id": "cam-abcdefgh", "track_id": 7}
    w.submit(FRAME, base, [FRAME, FRAME, FRAME])
    w.submit(FRAME, dict(base, track_id=8))                 # no frames buffered -> no clip, event kept
    deadline = time.time() + 5
    while len(posts) < 2 and time.time() < deadline:
        time.sleep(0.01)

    name = "1700000000.000-cam-abcd-7.mp4"
    assert recorded["path"] == os.path.join(worker.CLIP_DIR, name)
    assert recorded["size"] == (640, 360) and recorded["released"] is True
    assert len(recorded["frames"]) == 3
    first = [body for url, body in posts if url.endswith("/api/events")][0]
    assert first["clip"] == f"clips/{name}"
    assert first["snapshot_b64"]
    second = [body for url, body in posts if url.endswith("/api/events")][1]
    assert "clip" not in second                             # two frames cannot make a clip


def test_snapshot_writer_reports_a_failed_clip_and_a_failed_post(worker, monkeypatch):
    posts = []

    class Client:
        def post(self, url, json=None, **kw):
            posts.append((url, json or {}))
            if url.endswith("/api/events"):
                raise RuntimeError("api unreachable")
            return FakeResponse({"ok": True})

    class Buf:
        def tobytes(self):
            return b"\xff\xd8jpeg"

    class ClosedWriter:
        def __init__(self, *a, **k):
            pass

        def isOpened(self):
            return False

    monkeypatch.setattr(worker.cv2, "imencode", lambda ext, frame, params: (True, Buf()))
    monkeypatch.setattr(worker.cv2, "VideoWriter", ClosedWriter)
    w = worker.SnapshotWriter(Client())
    w.start()
    w.submit(FRAME, {"ts": 1.0, "camera_id": "cam-1", "track_id": 1}, [FRAME, FRAME, FRAME])
    deadline = time.time() + 5
    while len([1 for url, _ in posts if url.endswith("/api/activity")]) < 2 and time.time() < deadline:
        time.sleep(0.01)
    codes = [b.get("code") for url, b in posts if url.endswith("/api/activity")]
    assert "CLIP_WRITE_FAILED" in codes
    assert "EVENT_POST_FAILED" in codes


def test_snapshot_writer_counts_dropped_frames_instead_of_blocking(worker):
    class Client:
        def post(self, *a, **k):
            return FakeResponse({"ok": True})

    w = worker.SnapshotWriter(Client())
    w.q = SimpleNamespace(put_nowait=lambda item: (_ for _ in ()).throw(__import__("queue").Full()))
    w.submit(FRAME, {"ts": 1.0})
    assert w.dropped == 1


# ------------------------------------------------------- heartbeats, status
def test_health_and_status_heartbeats_carry_the_state(engine, monkeypatch):
    w = engine.worker
    mem = {"rss_mb": 10.0, "peak_mb": 20.0, "limit_mb": 100.0, "used_pct": 10.0,
           "oom_kills": 0, "pressure": {"some": 0.0}, "events": {}}
    monkeypatch.setattr(w, "memory_state", lambda: mem)
    assert w.post_health(engine.client) == mem
    health = engine.client.jsons("/api/worker/health")[-1]
    assert health["boot_id"] == w.BOOT_ID and health["mem"]["limit_mb"] == 100.0
    # the local beat the container/k8s probes read: written on the same volume as the snapshots
    beat = json.loads(pathlib.Path(w.HEARTBEAT).read_text())
    assert beat["boot_id"] == w.BOOT_ID and beat["pid"] == os.getpid()
    assert beat["mem"]["limit_mb"] == 100.0 and beat["ts"] > 0

    ch = w.Channel("cam-9", "Gate 9", "rtsp://x/1", 3)
    ch.state, ch.read_fps, ch.restarts = "connected", 24.0, 2
    w.post_status(engine.client, ch, 12.5)
    status = engine.client.jsons("/api/cameras/cam-9/status")[-1]
    assert status["state"] == "connected" and status["infer_ms"] == 12.5
    assert status["last_frame_ts"] is None                  # no frame seen yet
    ch.latest = FRAME
    w.post_status(engine.client, ch, None)
    assert engine.client.jsons("/api/cameras/cam-9/status")[-1]["last_frame_ts"] is not None


def test_a_failed_heartbeat_write_is_reported_not_raised(engine, monkeypatch):
    """A read-only /out must not turn the heartbeat into an exception inside the detection loop."""
    monkeypatch.setattr(engine.worker, "HEARTBEAT", "/proc/definitely-not-writable/beat.json")
    assert engine.worker.write_heartbeat({"used_pct": 1.0}) is False
    mem = engine.worker.post_health(engine.client)
    assert isinstance(mem, dict) and "used_pct" in mem      # the numbers are still returned, the disk was not
    assert engine.client.jsons("/api/worker/health")[-1]["boot_id"] == engine.worker.BOOT_ID


def test_post_activity_drops_debug_noise_unless_verbose(engine, monkeypatch):
    w = engine.worker
    monkeypatch.setattr(w, "VERBOSE", False)
    w.post_activity(engine.client, "debug", "VERIFY_REJECT", "rejected")
    assert engine.client.jsons("/api/activity") == []
    monkeypatch.setattr(w, "VERBOSE", True)
    w.post_activity(engine.client, "debug", "VERIFY_REJECT", "rejected")
    assert engine.client.jsons("/api/activity")[-1]["level"] == "debug"


def test_engine_run_boots_reports_memory_pressure_and_keeps_going(engine, monkeypatch):
    w, eng = engine.worker, engine.engine
    mem = {"rss_mb": 90.0, "peak_mb": 95.0, "limit_mb": 100.0, "used_pct": 90.0,
           "oom_kills": 1, "pressure": {"some": 1.0}, "events": {"oom_kill": 1}}
    monkeypatch.setattr(w, "memory_state", lambda: mem)

    class StopLoop(Exception):
        pass

    def stop(_seconds):
        raise StopLoop

    monkeypatch.setattr(w.time, "sleep", stop)
    with pytest.raises(StopLoop):
        eng.run()
    codes = engine.client.activity_codes()
    assert "WORKER_BOOT" in codes
    assert "MEMORY_PRESSURE" in codes                       # 90 % >= MEMORY_WARN_PCT
    pressure = [b for b in engine.client.jsons("/api/activity") if b["code"] == "MEMORY_PRESSURE"][0]
    assert pressure["level"] == "warn" and pressure["context"]["zone"] == "warn"
    assert engine.client.jsons("/api/worker/health")


def test_reader_reports_a_lost_channel_and_stops_cleanly(worker, monkeypatch):
    ch = worker.Channel("cam-1", "Gate", "rtsp://10.0.0.1:8554/s", 3)
    reads = {"n": 0}

    class Cap:
        def __init__(self, url, backend):
            self.url = url

        def set(self, *a):
            pass

        def isOpened(self):
            return True

        def read(self):
            reads["n"] += 1
            if reads["n"] > 2:
                ch.stop = True
                return False, None
            return True, FRAME

        def release(self):
            reads["released"] = True

    client = FakeClient()
    monkeypatch.setattr(worker.cv2, "VideoCapture", Cap)
    monkeypatch.setattr(worker, "CLIENT", client)
    worker.Reader(ch).run()
    assert ch.state == "reconnecting" and ch.last_error == "frame read failed"
    assert ch.restarts == 1 and ch.frame_no == 2
    codes = client.activity_codes()
    assert "CHANNEL_CONNECTED" in codes and "CHANNEL_LOST" in codes
    assert reads["released"] is True


def test_reader_backs_off_when_the_camera_cannot_be_opened(worker, monkeypatch):
    ch = worker.Channel("cam-2", "Gate 2", "rtsp://10.0.0.2:8554/s", 3)
    client = FakeClient()

    class Cap:
        def __init__(self, *a):
            pass

        def set(self, *a):
            pass

        def isOpened(self):
            return False

    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        ch.stop = True

    monkeypatch.setattr(worker.cv2, "VideoCapture", Cap)
    monkeypatch.setattr(worker.time, "sleep", sleep)
    monkeypatch.setattr(worker, "CLIENT", client)
    worker.Reader(ch).run()
    assert ch.state == "reconnecting" and ch.last_error == "cannot open rtsp"
    assert ch.restarts == 1
    assert sleeps and sleeps[0] == 1.0
    assert "CHANNEL_OPEN_FAILED" in client.activity_codes()


# ------------------------------------------------------------------ publish
def test_publish_pads_a_source_whose_width_is_not_a_multiple_of_32(worker, monkeypatch):
    seen: dict = {}
    fake_os = SimpleNamespace(
        environ={"SRC": "/data/clip.mp4", "RTSP_URL": "rtsp://127.0.0.1:8554/demo"},
        execvp=lambda prog, cmd: seen.setdefault("cmd", cmd),
    )
    monkeypatch.setattr(worker, "os", fake_os)
    monkeypatch.setattr(worker.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="1270,720\n"))
    worker.publish()
    assert "libx264" in seen["cmd"] and "-an" in seen["cmd"]


def test_publish_stream_copies_when_the_source_width_is_aligned(worker, monkeypatch):
    seen: dict = {}
    fake_os = SimpleNamespace(
        environ={"SRC": "/data/clip.mp4", "RTSP_URL": "rtsp://127.0.0.1:8554/demo"},
        execvp=lambda prog, cmd: seen.setdefault("cmd", cmd),
    )
    monkeypatch.setattr(worker, "os", fake_os)
    monkeypatch.setattr(worker.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="1280,720\n"))
    worker.publish()
    assert "copy" in seen["cmd"] and "libx264" not in seen["cmd"]


def test_the_clip_the_writer_produces_is_playable_in_a_browser(tmp_path, monkeypatch):
    """A clip Chromium refuses to decode is a feature that looks broken.

    `cv2.VideoWriter("mp4v")` writes MPEG-4 part 2, which no current browser plays. The writer therefore
    re-encodes to H.264; this test reads the produced file back and fails if the codec regressed.
    """
    import shutil
    import subprocess

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is not installed")

    from b2 import worker as worker_mod

    clip_dir = tmp_path / "clips"
    clip_dir.mkdir()
    monkeypatch.setattr(worker_mod, "CLIP_DIR", str(clip_dir))

    posted: list[dict] = []

    class FakeClient:
        def post(self, url, json=None, timeout=None, headers=None):
            posted.append(json or {})
            return type("R", (), {"status_code": 201})()

    writer = worker_mod.SnapshotWriter(FakeClient())
    writer.start()
    frames = [np.full((96, 128, 3), 60 + i, dtype=np.uint8) for i in range(4)]
    base = {"ts": 1700000000.5, "camera_id": "camera-1", "track_id": 7,
            "event_type": "enter", "object_class": "person", "confidence": 0.9}
    writer.submit(frames[0], base, frames)
    for _ in range(50):
        if posted:
            break
        import time as _time
        _time.sleep(0.1)
    assert posted, "the writer posted nothing"
    clip = posted[-1]["clip"]
    path = clip_dir / pathlib.Path(clip).name

    probe = subprocess.run(
        ["ffmpeg", "-i", str(path)], capture_output=True, text=True)
    assert "Video: h264" in probe.stderr, probe.stderr[-400:]
