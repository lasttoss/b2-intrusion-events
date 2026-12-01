"""Camera worker: one RTSP reader per camera, ONE shared model, bounded frame queues.

Design choices that matter when a single host has to carry many cameras:
  * one inference thread only — the CPU is the bottleneck, so it must not be oversubscribed;
  * each camera keeps a single-slot buffer: if inference is late, older frames are dropped, never queued;
  * reconnect with exponential backoff, the channel state is reported to the control plane;
  * the snapshot JPEG is encoded off the inference path (dedicated writer thread).
"""
from __future__ import annotations

import base64
import json
import os
import queue
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field

import cv2
import httpx
import numpy as np

from .annotate import ClipBuffer, draw
from .detect import Detector
from .meminfo import apply_memory_pressure, memory_state
from .tracker import Tracker
from .verify import verify
from .zones import Zone, ZoneEngine

API = os.getenv("API_BASE", "http://api:8080")
API_TOKEN = os.getenv("API_TOKEN", "").strip()
HEADERS = {"X-API-Key": API_TOKEN} if API_TOKEN else {}
MODEL = os.getenv("MODEL", "/models/yolov8n_640.onnx")
IMGSZ = int(os.getenv("IMGSZ", "640"))
CAMERA_POLL_S = float(os.getenv("CAMERA_POLL_S", "5"))
STATUS_EVERY_S = float(os.getenv("STATUS_EVERY_S", "2"))
LIVE_JPEG_EVERY_S = float(os.getenv("LIVE_JPEG_EVERY_S", "0.2"))
JPEG_QUALITY = int(os.getenv("JPEG_QUALITY", "80"))
OUT_DIR = os.getenv("OUT_DIR", "/out")
LIVE_DIR = os.path.join(OUT_DIR, "live")
CLIP_DIR = os.path.join(OUT_DIR, "clips")
CLIP_SECONDS = float(os.getenv("CLIP_SECONDS", "4"))
CLIP_WIDTH = int(os.getenv("CLIP_WIDTH", "512"))
MAX_INFLIGHT_EVENTS = int(os.getenv("MAX_INFLIGHT_EVENTS", "200"))
CLIP_FPS = float(os.getenv("CLIP_FPS", "5"))
VERBOSE = os.getenv("VERBOSE", "0") == "1"
BOOT_ID = f"{int(time.time())}-{os.getpid()}"
HEALTH_EVERY_S = float(os.getenv("HEALTH_EVERY_S", "3"))
# Local liveness proof: a file the container healthchecks and the k8s exec probe can read when the API is
# unreachable. It lives on /out with the snapshots, so no extra volume and no extra endpoint.
HEARTBEAT = os.path.join(OUT_DIR, "worker-heartbeat.json")
MEMORY_WARN_PCT = float(os.getenv("MEMORY_WARN_PCT", "80"))
MEMORY_CRIT_PCT = float(os.getenv("MEMORY_CRIT_PCT", "92"))
MEMORY_PRESSURE_MB = int(os.getenv("MEMORY_PRESSURE_MB", "0"))   # drill only


# ------------------------------------------------------------------ frame write
def transcode_to_h264(path: str, timeout: float = 60.0) -> bool:
    """Re-encode the clip to H.264 so a browser can actually play it.

    `cv2.VideoWriter` with the "mp4v" fourcc is the only encoder OpenCV ships reliably, and Chromium decodes
    none of it: the console's <video> element showed a black box at 0:00, which is how a working clip looks
    like a broken feature. The transcode is one ffmpeg call on a 4 s 512-wide file -- a few hundred ms on the
    writer thread, off the inference path -- and a failure keeps the original file rather than dropping the event.
    """
    tmp = f"{path}.h264.mp4"
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", path, "-an",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
             "-pix_fmt", "yuv420p", "-movflags", "+faststart", tmp],
            check=True, capture_output=True, timeout=timeout)
        os.replace(tmp, path)
        return True
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[snapshot] h264 transcode failed for {path}: {exc}", flush=True)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


class SnapshotWriter(threading.Thread):
    """Encodes and POSTs snapshots so JPEG work never blocks inference."""

    def __init__(self, client: httpx.Client):
        super().__init__(daemon=True)
        self.client = client
        self.q: queue.Queue = queue.Queue(maxsize=MAX_INFLIGHT_EVENTS)
        self.dropped = 0

    def submit(self, frame: np.ndarray, base: dict, clip_frames: list | None = None) -> None:
        try:
            self.q.put_nowait((frame, base, clip_frames))
        except queue.Full:
            self.dropped += 1

    def run(self) -> None:
        while True:
            item = self.q.get()
            frame, base = item[0], item[1]
            ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
            payload = dict(base)
            if ok:
                payload["snapshot_b64"] = base64.b64encode(buf.tobytes()).decode()
            clip_frames = item[2] if len(item) > 2 else None
            if clip_frames and len(clip_frames) >= 3:
                name = f"{payload['ts']:.3f}-{payload['camera_id'][:8]}-{payload['track_id']}.mp4"
                path = os.path.join(CLIP_DIR, name)
                h, w = clip_frames[0].shape[:2]
                vw = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), CLIP_FPS, (w, h))
                if vw.isOpened():
                    for f in clip_frames:
                        vw.write(f)
                    vw.release()
                    if not transcode_to_h264(path):
                        post_activity(self.client, "warn", "CLIP_NOT_PLAYABLE",
                                      "clip kept as mp4v: browsers cannot decode it",
                                      payload.get("camera_id"), {"path": path})
                    payload["clip"] = f"clips/{name}"
                else:
                    post_activity(self.client, "warn", "CLIP_WRITE_FAILED",
                                  "cannot open mp4 writer, event kept without clip",
                                  payload.get("camera_id"),
                                  {"path": path, "frames": len(clip_frames)})
            try:
                self.client.post(f"{API}/api/events", json=payload, timeout=5, headers=HEADERS)
            except Exception as exc:                      # network hiccup: keep the service alive
                print(f"[snapshot] post failed: {exc}", flush=True)
                post_activity(self.client, "error", "EVENT_POST_FAILED",
                              f"event POST failed: {exc}", base.get("camera_id"),
                              {"event_type": base.get("event_type")})


CLIENT = httpx.Client(timeout=5)


# ----------------------------------------------------------------- camera reader
@dataclass
class Channel:
    id: str
    name: str
    rtsp_url: str
    every_n: int = 3
    latest: np.ndarray | None = None
    frame_no: int = 0
    seq: int = 0
    read_seq: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)
    state: str = "connecting"
    restarts: int = 0
    uptime_start: float = 0.0
    last_error: str | None = None
    read_fps: float = 0.0
    stop: bool = False


class Reader(threading.Thread):
    def __init__(self, ch: Channel):
        super().__init__(daemon=True)
        self.ch = ch

    def run(self) -> None:
        backoff = 1.0
        while not self.ch.stop:
            cap = cv2.VideoCapture(self.ch.rtsp_url, cv2.CAP_FFMPEG)
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            if not cap.isOpened():
                self.ch.state, self.ch.last_error = "reconnecting", "cannot open rtsp"
                post_activity(CLIENT, "warn", "CHANNEL_OPEN_FAILED",
                              f"cannot open RTSP for {self.ch.name}, retry in {backoff:.0f}s",
                              self.ch.id, {"backoff_s": backoff, "attempt": self.ch.restarts + 1})
                time.sleep(backoff)
                backoff = min(backoff * 2, 15.0)
                self.ch.restarts += 1
                continue
            self.ch.state = "connected"
            self.ch.uptime_start = time.time()
            self.ch.last_error = None
            post_activity(CLIENT, "info", "CHANNEL_CONNECTED",
                          f"{self.ch.name} connected after {self.ch.restarts} restart(s)",
                          self.ch.id, {"restarts": self.ch.restarts, "every_n": self.ch.every_n})
            backoff = 1.0
            t_fps, n_fps = time.time(), 0
            while not self.ch.stop:
                ok, frame = cap.read()
                if not ok:
                    self.ch.state, self.ch.last_error = "reconnecting", "frame read failed"
                    self.ch.restarts += 1
                    post_activity(CLIENT, "warn", "CHANNEL_LOST",
                                  f"{self.ch.name} stopped delivering frames, reconnecting",
                                  self.ch.id, {"frames_before_loss": self.ch.frame_no,
                                               "restarts": self.ch.restarts})
                    break
                n_fps += 1
                with self.ch.lock:
                    self.ch.latest = frame
                    self.ch.frame_no += 1
                    self.ch.seq += 1
                now = time.time()
                if now - t_fps >= 1.0:
                    self.ch.read_fps = n_fps / (now - t_fps)
                    t_fps, n_fps = now, 0
            cap.release()
            if not self.ch.stop:
                time.sleep(min(backoff, 5.0))


# --------------------------------------------------------------------- control
def fetch_plan(client: httpx.Client) -> list[dict]:
    # `/api/plan`, not `/api/cameras`: the registry the console reads has the camera credentials redacted on
    # purpose, and a redacted RTSP URL cannot be opened. This is the machine view that still has them.
    cams = client.get(f"{API}/api/plan", headers=HEADERS).json()
    plan = []
    for cam in cams:
        if not cam.get("enabled", 1):
            continue
        zones = client.get(f"{API}/api/zones", params={"camera_id": cam["id"]}).json()
        plan.append({"camera": cam, "zones": zones})
    return plan


def post_activity(client: httpx.Client, level: str, code: str, message: str,
                  camera_id: str | None = None, context: dict | None = None,
                  component: str = "worker") -> None:
    """Fire-and-forget: an activity write must never slow the pipeline or crash the worker."""
    if level == "debug" and not VERBOSE:
        return
    try:
        client.post(f"{API}/api/activity", timeout=2, headers=HEADERS,
                    json={"level": level, "component": component, "code": code,
                          "message": message, "camera_id": camera_id, "context": context})
    except Exception:
        pass


def post_status(client: httpx.Client, ch: Channel, infer_ms: float | None) -> None:
    body = {"state": ch.state, "fps": round(ch.read_fps, 1), "infer_ms": infer_ms,
            "last_frame_ts": time.time() if ch.latest is not None else None,
            "restarts": ch.restarts, "uptime_start": ch.uptime_start, "last_error": ch.last_error}
    try:
        client.post(f"{API}/api/cameras/{ch.id}/status", json=body, timeout=3, headers=HEADERS)
    except Exception:
        pass


def write_heartbeat(mem: dict | None = None) -> bool:
    """Write the heartbeat file atomically and never raise: a full disk must not stop detection.

    `os.replace` means a probe reads either the previous beat or the new one, never half a JSON document.
    """
    try:
        tmp = HEARTBEAT + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"boot_id": BOOT_ID, "pid": os.getpid(), "ts": time.time(), "mem": mem or {}}, fh)
        os.replace(tmp, HEARTBEAT)
        return True
    except OSError:
        return False


def post_health(client: httpx.Client) -> None:
    """Heartbeat with the cgroup numbers. The API turns gaps and boot changes into evidence."""
    mem = memory_state()
    body = {"boot_id": BOOT_ID, "pid": os.getpid(), "ts": time.time(),
            "cameras": len(getattr(post_health, "_channels", []) or []),
            "mem": mem}
    try:
        client.post(f"{API}/api/worker/health", json=body, timeout=3, headers=HEADERS)
    except Exception:
        pass
    write_heartbeat(mem)          # after the POST: the probe must not see a beat the API never got
    return mem


class Engine:
    def __init__(self) -> None:
        self.detector = Detector(MODEL, IMGSZ)
        self.client = httpx.Client(timeout=10)
        self.writer = SnapshotWriter(self.client)
        self.writer.start()
        self.channels: dict[str, Channel] = {}
        self.readers: dict[str, Reader] = {}
        self.trackers: dict[str, Tracker] = {}
        self.engines: dict[str, ZoneEngine] = {}
        self.seen: dict[str, int] = {}
        self.plan_sig: dict[str, tuple] = {}
        self.zone_sig: dict[str, tuple] = {}
        self.live_written: dict[str, float] = {}
        self.clips = ClipBuffer(seconds=CLIP_SECONDS, fps=CLIP_FPS)
        os.makedirs(CLIP_DIR, exist_ok=True)

    # ---- plan sync: add/remove channels when the registry changes
    def sync_plan(self) -> None:
        try:
            plan = fetch_plan(self.client)
        except Exception as exc:
            print(f"[plan] api unreachable: {exc}", flush=True)
            return
        want = {}
        for item in plan:
            cam = item["camera"]
            sig = (cam["rtsp_url"], cam["every_n"])
            want[cam["id"]] = sig
            if cam["id"] not in self.channels:
                ch = Channel(cam["id"], cam["name"], cam["rtsp_url"], cam["every_n"])
                self.channels[cam["id"]] = ch
                rd = Reader(ch)
                rd.start()
                self.readers[cam["id"]] = rd
                self.trackers[cam["id"]] = Tracker()
                print(f"[plan] + camera {cam['name']} ({cam['id']}) {cam['rtsp_url']}", flush=True)
                post_activity(self.client, "info", "CAMERA_ADDED",
                              f"worker started channel for {cam['name']}", cam["id"],
                              {"every_n": cam["every_n"], "zones": len(item["zones"])})
            elif self.plan_sig.get(cam["id"]) != sig:
                self.channels[cam["id"]].stop = True
                ch = Channel(cam["id"], cam["name"], cam["rtsp_url"], cam["every_n"])
                self.channels[cam["id"]] = ch
                rd = Reader(ch)
                rd.start()
                self.readers[cam["id"]] = rd
                print(f"[plan] ~ camera {cam['name']} reloaded", flush=True)
                post_activity(self.client, "info", "CAMERA_RELOADED",
                              f"config changed for {cam['name']}, channel restarted", cam["id"],
                              {"every_n": cam["every_n"]})
            zones = [Zone(z["id"], z["camera_id"], z["name"],
                          [tuple(p) for p in z["polygon"]],
                          z["min_frames"], z["dwell_s"], z["cooldown_s"]) for z in item["zones"]]
            # Rebuild the state machine only when the plan actually changed. Assigning a fresh `ZoneEngine`
            # on every poll threw away the cooldown and occupancy state every CAMERA_POLL_S seconds, so the
            # duplicate suppression stopped working 5 s after it started.
            zone_sig = tuple((z.zone_id, z.name, tuple(z.polygon), z.min_frames_inside,
                              z.dwell_seconds, z.cooldown_seconds) for z in zones)
            if self.zone_sig.get(cam["id"]) != zone_sig:
                self.engines[cam["id"]] = ZoneEngine(zones)
                self.zone_sig[cam["id"]] = zone_sig
        for cid in list(self.channels):
            if cid not in want:
                self.channels[cid].stop = True
                self.channels.pop(cid, None)
                self.readers.pop(cid, None)
                self.trackers.pop(cid, None)
                self.engines.pop(cid, None)
                self.zone_sig.pop(cid, None)
                print(f"[plan] - camera {cid}", flush=True)
                post_activity(self.client, "info", "CAMERA_REMOVED",
                              "channel removed, registry no longer lists it", cid)
        self.plan_sig = want

    # ---- one inference step for one camera
    def step(self, cid: str) -> float | None:
        ch = self.channels[cid]
        with ch.lock:
            if ch.latest is None or self.seen.get(cid) == ch.seq:
                return None
            frame = ch.latest
            skipped = ch.seq - self.seen.get(cid, ch.seq) - 1
            self.seen[cid] = ch.seq
            frame_no = ch.frame_no
        # every_n is the one knob that trades latency for CPU, so it has to be applied here and not
        # merely stored: without this test the worker ran the detector on every frame of every channel
        # (~90 inferences/s at four 24-30 fps sources) and pinned 15 of 16 logical cores. Measured
        # before/after is in docs/logs/every_n-*.log.
        if ch.every_n > 1 and frame_no % ch.every_n:
            return None
        if skipped > 30:                      # > ~1 s of frames dropped for this camera
            post_activity(self.client, "warn", "FRAME_DROP",
                          f"{skipped} frames skipped on {ch.name} (inference behind)",
                          cid, {"skipped": skipped, "pending_cameras": len(self.channels)})
        t0 = time.perf_counter()
        dets = self.detector(frame)
        infer_ms = (time.perf_counter() - t0) * 1000
        h, w = frame.shape[:2]
        now = time.time()

        tracks = self.trackers[cid].update(dets, now)
        events = self.engines[cid].evaluate(tracks, w, h, now, frame_no)

        # annotated view: same picture a human sees, so the evidence explains itself
        scale = min(1.0, CLIP_WIDTH / float(w))
        small = cv2.resize(frame, (int(w * scale), int(h * scale))) if scale < 1.0 else frame
        annotated = draw(small,
                         [[(x, y) for x, y in z.polygon] for z in self.engines[cid].zones],
                         [((t.box[0] * scale, t.box[1] * scale, t.box[2] * scale, t.box[3] * scale),
                           t.cls_name, t.best_conf) for t in tracks],
                         banner=f"{ch.name}  {time.strftime('%H:%M:%S')}  "
                                f"{int(1 / max(infer_ms / 1000, 1e-6))} fps infer")
        self.clips.push(cid, annotated)

        # latest analysed frame for the browser (atomic rename)
        if now - self.live_written.get(cid, 0) >= LIVE_JPEG_EVERY_S:
            ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 70])
            if ok:
                tmp = os.path.join(LIVE_DIR, f".{cid}.jpg.tmp")
                final = os.path.join(LIVE_DIR, f"{cid}.jpg")
                with open(tmp, "wb") as fh:
                    fh.write(buf.tobytes())
                os.replace(tmp, final)
                self.live_written[cid] = now

        for ev in events:
            zone = next(z for z in self.engines[cid].zones if z.zone_id == ev.zone_id)
            verdict = verify(ev.track, zone, tuple(ev.evidence.get("anchor", (0, 0))), (h, w),
                             event_type=ev.event_type)
            if not verdict.accepted:
                print(f"[verify] drop {ev.event_type} {ev.track.cls_name} zone={ev.zone_id} "
                      f"score={verdict.score} {verdict.reasons}", flush=True)
                post_activity(self.client, "debug", "VERIFY_REJECT",
                              f"{ev.event_type} {ev.track.cls_name} rejected (score {verdict.score})",
                              cid, {"reasons": verdict.reasons, "zone_id": ev.zone_id,
                                    "track_id": ev.track.tid, "frame_no": ev.frame_no})
                continue
            # `type` and `decision` follow the event contract: the category is always "intrusion", the decision is the
            # state-machine stage. The verify score belongs in evidence, not in a field named "decision" --
            # it was there, and it made the field mean two different things depending on who read it.
            base = {"ts": ev.ts, "type": "intrusion", "camera_id": ev.camera_id, "zone_id": ev.zone_id,
                    "event_type": ev.event_type, "object_class": ev.track.cls_name,
                    "confidence": round(ev.track.best_conf, 3), "frame_no": ev.frame_no,
                    "track_id": ev.track.tid, "decision": ev.event_type,
                    "evidence": {**ev.evidence, "reasons": verdict.reasons, "score": verdict.score,
                                 "bbox": [round(v, 1) for v in ev.track.box]}}
            clip_frames = list(self.clips.frames.get(cid, []))
            if self.writer.q.full():
                post_activity(self.client, "warn", "SNAPSHOT_QUEUE_FULL",
                              "snapshot writer backlog, event kept without image", cid,
                              {"queue_size": self.writer.q.maxsize})
            self.writer.submit(annotated, base, clip_frames)
            print(f"[event] {ev.event_type:<5} {ev.track.cls_name:<10} zone={ev.zone_id:<10} "
                  f"track={ev.track.tid} conf={ev.track.best_conf:.2f} score={verdict.score}", flush=True)
        return infer_ms

    def run(self) -> None:
        print(f"[engine] model={MODEL} imgsz={IMGSZ} threads={os.cpu_count()} boot={BOOT_ID}", flush=True)
        mem = memory_state()
        post_activity(self.client, "info", "WORKER_BOOT",
                      f"worker started, boot_id={BOOT_ID}", None,
                      {"boot_id": BOOT_ID, "pid": os.getpid(), "limit_mb": mem["limit_mb"],
                       "model": MODEL, "imgsz": IMGSZ, "threads": os.cpu_count(),
                       "pressure_test_mb": MEMORY_PRESSURE_MB})
        post_health(self.client)      # beat before any risky work, so the API knows this boot existed
        if MEMORY_PRESSURE_MB:
            print(f"[drill] allocating {MEMORY_PRESSURE_MB} MB to provoke an OOM kill", flush=True)
            post_activity(self.client, "warn", "MEMORY_DRILL_STARTED",
                          f"allocating {MEMORY_PRESSURE_MB} MB on purpose", None,
                          {"requested_mb": MEMORY_PRESSURE_MB, "limit_mb": mem["limit_mb"]})
            _held = apply_memory_pressure(MEMORY_PRESSURE_MB)
        t_plan = t_status = t_health = 0.0
        mem_zone = "ok"
        last_infer: dict[str, float] = {}
        while True:
            now = time.time()
            if now - t_plan >= CAMERA_POLL_S:
                self.sync_plan()
                t_plan = now
            for cid, ch in list(self.channels.items()):
                infer_ms = self.step(cid)
                if infer_ms is not None:
                    last_infer[cid] = infer_ms
            if now - t_health >= HEALTH_EVERY_S:
                post_health(self.client)
                t_health = now
                m = memory_state()
                pct = m["used_pct"] or 0
                new_zone = ("crit" if pct >= MEMORY_CRIT_PCT
                            else "warn" if pct >= MEMORY_WARN_PCT else "ok")
                if new_zone != mem_zone:
                    level = {"crit": "error", "warn": "warn", "ok": "info"}[new_zone]
                    post_activity(self.client, level, "MEMORY_PRESSURE",
                                  f"worker memory {m['rss_mb']} MB of {m['limit_mb']} MB ({pct}%)",
                                  None, {"rss_mb": m["rss_mb"], "limit_mb": m["limit_mb"],
                                         "used_pct": pct, "peak_mb": m["peak_mb"],
                                         "zone": new_zone, "pressure": m["pressure"],
                                         "oom_kills": m["oom_kills"]})
                    mem_zone = new_zone

            if now - t_status >= STATUS_EVERY_S:
                for cid, ch in self.channels.items():
                    post_status(self.client, ch, last_infer.get(cid))
                t_status = now
            time.sleep(0.001)


def publish() -> None:
    """Demo source: loop a local file into an RTSP path, exactly what the task asks for.

    Two details that were both learned from a camera that kept dropping:
    - `-an` drops the audio track. The supplied clips carry AAC, and copying AAC into RTP makes ffmpeg
      fail with "Error muxing a packet / Broken pipe" on some sources, which looks exactly like a bad
      camera and sends you hunting in the wrong place. Analytics does not use audio.
    - the path may be an odd width (one supplied clip is 1270x720). H264 in RTP wants macroblock-aligned
      frames, so such a source is padded to the next multiple of 32 and re-encoded rather than copied.
    """
    src = os.environ["SRC"]
    url = os.environ["RTSP_URL"]
    base = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-re", "-stream_loop", "-1", "-i", src, "-an"]
    copy_cmd = base + ["-c", "copy", "-f", "rtsp", "-rtsp_transport", "tcp", url]
    pad_cmd = base + ["-vf", "pad=ceil(iw/32)*32:ceil(ih/32)*32", "-c:v", "libx264",
                      "-preset", "veryfast", "-tune", "zerolatency", "-g", "30",
                      "-f", "rtsp", "-rtsp_transport", "tcp", url]
    probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                            "-show_entries", "stream=width,height", "-of", "csv=p=0", src],
                           capture_output=True, text=True)
    width = 0
    try:
        width = int(probe.stdout.strip().split(",")[0])
    except (ValueError, IndexError):
        pass
    cmd = copy_cmd if width % 32 == 0 else pad_cmd
    if cmd is pad_cmd:
        print(f"[publish] source width {width} is not a multiple of 32: padding and re-encoding", flush=True)
    print("[publish] " + " ".join(cmd), flush=True)
    os.execvp(cmd[0], cmd)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "detect"
    if mode == "publish":
        publish()
    else:
        os.makedirs(LIVE_DIR, exist_ok=True)
        Engine().run()
