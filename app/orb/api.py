"""Single-host control plane: cameras, zones, events, live frames and the WebSocket feed.

The worker never touches the database; it only POSTs events and status here. That keeps one
writer (this process) and makes the worker restartable without corrupting state.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .db import Store

OUT = Path(os.getenv("OUT_DIR", "/out"))
DB = os.getenv("DB_PATH", str(OUT / "b2.db"))
FRAME_DIR = OUT / "live"
SNAP_DIR = OUT / "snap"

API_TOKEN = os.getenv("API_TOKEN", "").strip()
store = Store(DB)
store.init()
FRAME_DIR.mkdir(parents=True, exist_ok=True)
SNAP_DIR.mkdir(parents=True, exist_ok=True)

# ------------------------------------------------------------------- SLO rules
# Thresholds live next to the code so the alert an operator sees and the rule that produced it
# cannot drift apart. The same thresholds exist in deploy/monitor/alerts.yml for Prometheus;
# this in-app watcher exists so a single box still alerts when no monitoring stack is installed.
SLO = {
    "channel_frame_age_s": 30.0,     # no frame for this long -> channel down
    "infer_slow_ms": 150.0,          # p50 above this for two checks -> saturated
    "restarts_10m": 3,               # more restarts than this -> flapping
    "no_events_min": 10.0,           # connected cameras but no events -> check the zones
    "renotify_s": 300.0,             # do not repeat the same alert more often than this
}
ACTIVE: dict[str, dict] = {}
_LAST_FIRED: dict[str, float] = {}


def evaluate_slo() -> list[dict]:
    """Read the current state and return the alerts that are true right now."""
    now = time.time()
    status = store.list_status()
    cams = [c for c in store.list_cameras() if c["enabled"]]
    alerts: list[dict] = []

    for cam in cams:
        st = status.get(cam["id"], {})
        age = now - (st.get("last_frame_ts") or 0)
        # a camera added a moment ago has no status row yet — that is a start-up race, not an incident
        if not st and now - cam["created_at"] < 60:
            continue
        if st.get("state") != "connected" or age > SLO["channel_frame_age_s"]:
            if not st:
                why = "no worker report yet (registered but never analysed)"
            elif st.get("state") != "connected":
                why = f"channel {st.get('state')}"
            else:
                why = f"no frame for {age:.0f}s"
            alerts.append({"code": "ALERT_CHANNEL_DOWN", "severity": "critical", "camera_id": cam["id"],
                           "message": f"{cam['name']}: {why}",
                           "context": {"state": st.get("state"), "frame_age_s": round(age, 1),
                                       "restarts": st.get("restarts", 0)}})
        if (st.get("infer_ms") or 0) > SLO["infer_slow_ms"]:
            alerts.append({"code": "ALERT_INFER_SLOW", "severity": "warning", "camera_id": cam["id"],
                           "message": f"{cam['name']}: inference p50 {st['infer_ms']:.0f} ms",
                           "context": {"infer_ms": round(st["infer_ms"], 1),
                                       "threshold_ms": SLO["infer_slow_ms"]}})
        flapping = [a for a in store.list_activity(code="CHANNEL_OPEN_FAILED", camera_id=cam["id"], limit=50)
                    if now - a["ts"] <= 600]
        if len(flapping) > SLO["restarts_10m"]:
            alerts.append({"code": "ALERT_CHANNEL_FLAPPING", "severity": "warning", "camera_id": cam["id"],
                           "message": f"{cam['name']}: {len(flapping)} failed opens in 10 min",
                           "context": {"open_failures_10m": len(flapping),
                                       "restarts_total": st.get("restarts", 0)}})

    # worker-level rules: silence and memory pressure are what precede an OOM kill
    worker_age = now - WORKER["last_seen"] if WORKER["last_seen"] else None
    if worker_age is not None and worker_age > SLO["worker_silent_s"]:
        alerts.append({"code": "ALERT_WORKER_SILENT", "severity": "critical", "camera_id": None,
                       "message": f"worker silent for {worker_age:.0f}s (killed, crashed or stopped)",
                       "context": {"last_seen_age_s": round(worker_age, 1),
                                   "last_boot": WORKER["boot_id"],
                                   "last_mem_pct": WORKER.get("last_pct")}})
    mem_pct = (WORKER.get("mem") or {}).get("used_pct") or 0
    if mem_pct >= SLO["memory_warn_pct"]:
        sev = "critical" if mem_pct >= SLO["memory_crit_pct"] else "warning"
        alerts.append({"code": "ALERT_MEMORY_PRESSURE", "severity": sev, "camera_id": None,
                       "message": f"worker memory {mem_pct:.0f}% of limit "
                                  f"({(WORKER.get('mem') or {}).get('rss_mb')} MB)",
                       "context": {"used_pct": mem_pct, "limit_mb": (WORKER.get("mem") or {}).get("limit_mb"),
                                   "peak_mb": (WORKER.get("mem") or {}).get("peak_mb"),
                                   "pressure": (WORKER.get("mem") or {}).get("pressure")}})
    recent_oom = [r for r in WORKER["restart_history"]
                  if r["probable_oom"] and now - r["ts"] <= 600]
    if recent_oom:
        r = recent_oom[-1]
        alerts.append({"code": "ALERT_OOM_KILL", "severity": "critical", "camera_id": None,
                       "message": f"worker restarted after memory pressure {now - r['ts']:.0f}s ago "
                                  f"(boot {r['previous_boot']})",
                       "context": {"previous_boot": r["previous_boot"],
                                   "peak_mem_pct": r["peak_mem_pct"], "gap_s": r["gap_s"],
                                   "restarts_total": WORKER["restarts"]}})

    connected = [c for c in cams if status.get(c["id"], {}).get("state") == "connected"]
    if connected:
        events = store.list_events(limit=1)
        last = events[0]["ts"] if events else 0
        quiet_min = (now - last) / 60
        if last and quiet_min > SLO["no_events_min"]:
            alerts.append({"code": "ALERT_NO_EVENTS", "severity": "info", "camera_id": None,
                           "message": f"no events for {quiet_min:.0f} min with {len(connected)} channel(s) up",
                           "context": {"quiet_min": round(quiet_min, 1),
                                       "channels_up": len(connected)}})
    return alerts


async def slo_watcher() -> None:
    """Re-evaluate every 10 s. Alerts are written to the activity log (deduped) and pushed to the UI."""
    while True:
        try:
            current = {f"{a['code']}|{a['camera_id'] or '-'}": a for a in evaluate_slo()}
            ACTIVE.clear()
            ACTIVE.update(current)
            for key, alert in current.items():
                last = _LAST_FIRED.get(key, 0)
                if time.time() - last < SLO["renotify_s"]:
                    continue
                _LAST_FIRED[key] = time.time()
                level = "error" if alert["severity"] == "critical" else (
                    "warn" if alert["severity"] == "warning" else "info")
                store.add_activity(level, "slo", alert["code"], alert["message"],
                                   alert["camera_id"], alert["context"])
                await hub.broadcast({"type": "alert", **alert})
        except Exception as exc:                     # a broken rule must not kill the API
            print(f"[slo] watcher error: {exc}", flush=True)
        await asyncio.sleep(10)


@asynccontextmanager
async def lifespan(_: FastAPI):
    store.add_activity("warn" if not API_TOKEN else "info", "api",
                       "AUTH_DISABLED" if not API_TOKEN else "AUTH_ENABLED",
                       "write endpoints are open (API_TOKEN not set)" if not API_TOKEN
                       else "write endpoints require X-API-Key", None,
                       {"token_required": bool(API_TOKEN)})
    task = asyncio.create_task(slo_watcher())
    try:
        yield
    finally:
        task.cancel()


TAGS = [
    {"name": "cameras", "description": "Camera registry and per-channel state. The worker polls this "
                                       "list every 5 s; nothing is configured by editing files."},
    {"name": "zones", "description": "Regions of interest per camera, in normalised [0,1] polygon "
                                     "coordinates. A zone belongs to exactly one camera."},
    {"name": "events", "description": "Intrusion events. Each row carries the decision and the reasons "
                                      "of the second-stage verifier, so a reviewer can replay the rule."},
    {"name": "activity", "description": "Operational timeline: what the system did, in order, with a "
                                        "stable code and a JSON context. First place to look at 3 a.m."},
    {"name": "health", "description": "Worker heartbeat, SLO alerts, Prometheus text, support bundle."},
    {"name": "media", "description": "Live frames and event snapshots (JPEG / MJPEG)."},
]

app = FastAPI(
    title="B2 intrusion events",
    version="0.1.0",
    lifespan=lifespan,
    description=(
        "Detect a person or a vehicle entering a region of interest on an RTSP stream, store the event "
        "with its evidence, and show it on a web UI.\n\n"
        "**How the pieces talk**\n"
        "1. `ffmpeg` loops a file into an RTSP path served by mediamtx (demo only — a real camera is "
        "registered directly).\n"
        "2. The worker reads the registry from this API, decodes, runs YOLOv8n, tracks, evaluates zones, "
        "verifies, and **POSTs** events and its own state back. The worker never writes the database.\n"
        "3. The browser reads the registry, the ledger of events and a live JPEG stream, and receives "
        "pushes over `/ws/events`.\n\n"
        "**Conventions**: timestamps are Unix seconds (float, UTC). Polygons are `[[x, y], …]` in "
        "[0,1] of the analysed frame. `decision` is `accepted(score=…)`; `evidence.reasons` lists every "
        "gate that ran. Mutating calls need `X-API-Key` when `API_TOKEN` is set.\n\n"
        "Async (push) contract: `/asyncapi.yaml`."
    ),
    contact={"name": "Tran Trung Dung", "email": "3w.rain@gmail.com"},
    license_info={"name": "MIT"},
    openapi_tags=TAGS,
)

# ----------------------------------------------------------------------- auth
# Mutating calls are protected when API_TOKEN is set. Reads stay open on purpose: a browser on the
# plant LAN shows the grid without a login, and the demo is not a login screen. If the token is not
# set, that fact is written to the activity log at boot instead of being hidden.
WRITE_METHODS = {"POST", "PATCH", "PUT", "DELETE"}
OPEN_PATHS = {"/api/events", "/api/activity", "/api/worker/health", "/api/cameras"}  # worker identity


@app.middleware("http")
async def require_token(request, call_next):
    if API_TOKEN and request.method in WRITE_METHODS:
        path = request.url.path
        machine_call = path in OPEN_PATHS or path.endswith("/status")
        if not machine_call or request.headers.get("x-api-key") != API_TOKEN:
            ok = request.headers.get("x-api-key") == API_TOKEN
            if not ok:
                return JSONResponse({"detail": "missing or wrong X-API-Key"}, status_code=401)
    return await call_next(request)




# --------------------------------------------------------------------- schemas
class CameraIn(BaseModel):
    name: str
    rtsp_url: str
    resolution: str | None = None
    target_fps: int = Field(5, ge=1, le=30)
    every_n: int = Field(3, ge=1, le=30)


class CameraPatch(BaseModel):
    name: str | None = None
    rtsp_url: str | None = None
    resolution: str | None = None
    target_fps: int | None = Field(None, ge=1, le=30)
    every_n: int | None = Field(None, ge=1, le=30)
    enabled: int | None = None


class ZoneIn(BaseModel):
    camera_id: str
    name: str
    polygon: list[list[float]]
    min_frames: int = 3
    dwell_s: float = 3.0
    cooldown_s: float = 8.0


class EventIn(BaseModel):
    ts: float
    camera_id: str
    zone_id: str | None = None
    event_type: str
    object_class: str
    confidence: float
    frame_no: int
    track_id: int
    decision: str
    evidence: dict
    snapshot_b64: str | None = None
    # relative path written by the worker when it managed to encode the clip (clips/<name>.mp4).
    # Field ordering matters for exactly one reason: without it the payload was silently dropped by
    # pydantic, so the column stayed NULL while the mp4 files piled up on disk.
    clip: str | None = None


class ActivityIn(BaseModel):
    level: str = Field("info", pattern="^(debug|info|warn|error)$")
    component: str = "worker"
    code: str
    message: str
    camera_id: str | None = None
    context: dict | None = None


class WorkerHealthIn(BaseModel):
    boot_id: str
    pid: int | None = None
    ts: float = 0.0
    cameras: int | None = None
    mem: dict = Field(default_factory=dict)


class StatusIn(BaseModel):
    state: str
    fps: float | None = None
    infer_ms: float | None = None
    last_frame_ts: float | None = None
    restarts: int | None = None
    uptime_start: float | None = None
    last_error: str | None = None


# ------------------------------------------------------------------- websocket
class Hub:
    def __init__(self) -> None:
        self.clients: set[WebSocket] = set()

    async def join(self, ws: WebSocket) -> None:
        await ws.accept()
        self.clients.add(ws)

    def drop(self, ws: WebSocket) -> None:
        self.clients.discard(ws)

    async def broadcast(self, payload: dict) -> None:
        dead = []
        for ws in list(self.clients):
            try:
                await ws.send_text(json.dumps(payload, ensure_ascii=False))
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)


hub = Hub()


@app.websocket("/ws/events")  # WebSocket routes never appear in the OpenAPI document, so no tags
async def ws_events(ws: WebSocket):
    await hub.join(ws)
    try:
        await ws.send_text(json.dumps({"type": "hello", "ts": time.time()}))
        while True:
            await ws.receive_text()          # keepalive from the browser
    except WebSocketDisconnect:
        hub.drop(ws)


# --------------------------------------------------------------------- cameras
@app.get("/api/cameras", tags=["cameras"])
def list_cameras():
    status = store.list_status()
    out = []
    for cam in store.list_cameras():
        st = status.get(cam["id"], {})
        out.append({**cam, "status": st.get("state", "unknown"),
                    "fps": st.get("fps"), "infer_ms": st.get("infer_ms"),
                    "restarts": st.get("restarts", 0),
                    "uptime_s": round(time.time() - st["uptime_start"], 1) if st.get("uptime_start") else None,
                    "last_error": st.get("last_error")})
    return out


@app.get("/api/cameras/{cid}", tags=["cameras"])
def get_camera(cid: str):
    cam = store.get_camera(cid)
    if not cam:
        raise HTTPException(404, "camera not found")
    return cam


@app.post("/api/cameras", status_code=201)
def create_camera(payload: CameraIn):
    return store.create_camera(payload.name, payload.rtsp_url, payload.resolution,
                               payload.target_fps, payload.every_n)


@app.patch("/api/cameras/{cid}", tags=["cameras"])
def patch_camera(cid: str, payload: CameraPatch):
    if not store.get_camera(cid):
        raise HTTPException(404, "camera not found")
    return store.update_camera(cid, payload.model_dump(exclude_none=True))


@app.delete("/api/cameras/{cid}", status_code=204)
def delete_camera(cid: str):
    if not store.delete_camera(cid):
        raise HTTPException(404, "camera not found")
    return Response(status_code=204)


@app.post("/api/cameras/{cid}/status", tags=["health"])
async def post_status(cid: str, payload: StatusIn):
    if not store.get_camera(cid):
        raise HTTPException(404, "camera not found")
    store.set_status(cid, payload.state, payload.fps, payload.infer_ms, payload.last_frame_ts,
                     payload.restarts, payload.uptime_start, payload.last_error)
    await hub.broadcast({"type": "status", "camera_id": cid, **payload.model_dump()})
    return {"ok": True}


# -------------------------------------------------------------------- activity
@app.post("/api/activity", status_code=201)
async def post_activity(payload: ActivityIn):
    """The worker reports what it did and what went wrong; the API keeps the timeline."""
    aid = store.add_activity(payload.level, payload.component, payload.code, payload.message,
                             payload.camera_id, payload.context)
    entry = {"id": aid, "ts": time.time(), **payload.model_dump()}
    if payload.level in ("warn", "error"):
        await hub.broadcast({"type": "activity", **entry})
    return entry


@app.get("/api/activity", tags=["activity"])
def list_activity(level: str | None = None, component: str | None = None,
                  camera_id: str | None = None, code: str | None = None, limit: int = 200):
    return store.list_activity(level, component, camera_id, code, limit)


@app.get("/api/activity/summary", tags=["activity"])
def activity_summary(window_s: int = 900):
    return store.activity_summary(min(max(window_s, 60), 86400))


@app.get("/api/debug/bundle", tags=["health"])
async def debug_bundle(activity_limit: int = 300):
    """Everything an on-call engineer needs to hand over a problem without SSH.

    Deliberately contains no secrets: RTSP URLs are reduced to host:port, because camera
    credentials live in URLs and a support bundle gets pasted into tickets.
    """
    def scrub(url: str) -> str:
        try:
            from urllib.parse import urlparse
            u = urlparse(url)
            return f"{u.scheme}://{u.hostname}:{u.port or ''}/{u.path.lstrip('/')}".replace("//", "//").rstrip(":")
        except Exception:
            return "unparsable"

    cameras = []
    status = store.list_status()
    for cam in store.list_cameras():
        st = status.get(cam["id"], {})
        cameras.append({"id": cam["id"], "name": cam["name"], "rtsp": scrub(cam["rtsp_url"]),
                        "every_n": cam["every_n"], "enabled": bool(cam["enabled"]),
                        "state": st.get("state"), "read_fps": st.get("fps"),
                        "infer_ms": st.get("infer_ms"), "restarts": st.get("restarts", 0),
                        "uptime_s": round(time.time() - st["uptime_start"], 1) if st.get("uptime_start") else None,
                        "last_error": st.get("last_error")})
    return {
        "generated_at": time.time(),
        "version": app.version,
        "runtime": {"python": os.sys.version.split()[0], "cpu_count": os.cpu_count(),
                    "onnxruntime": _ort_version(), "opencv": _cv2_version()},
        "counts": {"cameras": len(cameras), "zones": len(store.list_zones()),
                   "events": store.event_counts()},
        "cameras": cameras,
        "activity_summary": store.activity_summary(),
        "activity_tail": store.list_activity(limit=min(max(activity_limit, 1), 1000)),
        "status": store.list_status(),
        "worker": {"boot_id": WORKER["boot_id"], "pid": WORKER["pid"],
                   "last_seen_age_s": round(time.time() - WORKER["last_seen"], 1) if WORKER["last_seen"] else None,
                   "restarts": WORKER["restarts"], "probable_oom": WORKER["probable_oom"],
                   "restart_history": WORKER["restart_history"][-10:],
                   "memory": WORKER["mem"]},
        "alerts": list(ACTIVE.values()) or evaluate_slo(),
    }


def _ort_version() -> str | None:
    try:
        import onnxruntime
        return onnxruntime.__version__
    except Exception:
        return None


def _cv2_version() -> str | None:
    try:
        import cv2
        return cv2.__version__
    except Exception:
        return None


# ---------------------------------------------------------------- worker health
WORKER: dict = {"boot_id": None, "last_seen": 0.0, "mem": {}, "pid": None,
                "previous_boot": None, "restarts": 0, "probable_oom": False,
                "last_oom_kills": 0, "boot_pct_max": 0.0,
                "restart_history": []}   # [{ts, probable_oom, previous_boot, evidence}]

SLO.update({"worker_silent_s": 15.0, "memory_warn_pct": 85.0, "memory_crit_pct": 95.0})


@app.post("/api/worker/health", tags=["health"])
async def worker_health(payload: WorkerHealthIn):
    """Heartbeat from the worker. A change of boot_id, a silence, or a rising oom_kill counter
    is the only reliable evidence that the process died — the process cannot report its own kill."""
    now = time.time()
    mem = payload.mem or {}
    prev_boot = WORKER["boot_id"]
    gap = now - WORKER["last_seen"] if WORKER["last_seen"] else 0.0

    if prev_boot and payload.boot_id != prev_boot:
        WORKER["previous_boot"] = prev_boot
        WORKER["restarts"] += 1
        # Two independent hints, because a fast kill leaves no heartbeat behind:
        #   a) the last heartbeat was already over the warning threshold;
        #   b) a memory-pressure row (drill or real) was written just before the process went away.
        recent_pressure = [a for a in store.list_activity(limit=12)
                           if a["code"] in ("MEMORY_PRESSURE", "MEMORY_DRILL_STARTED",
                                            "OOM_KILL_DETECTED") and now - a["ts"] <= 120]
        peak_pct = max(WORKER.get("boot_pct_max") or 0, WORKER.get("last_pct") or 0)
        oom_guess = (peak_pct >= SLO["memory_warn_pct"] or bool(recent_pressure))
        WORKER["probable_oom"] = bool(oom_guess)
        level = "error" if oom_guess else "warn"
        store.add_activity(level, "worker", "WORKER_RESTARTED",
                           f"worker restarted (boot {prev_boot} -> {payload.boot_id})"
                           + (" after memory pressure — probable OOM kill" if oom_guess else ""),
                           None,
                           {"previous_boot": prev_boot, "new_boot": payload.boot_id,
                            "gap_s": round(gap, 1), "last_mem_pct": round(peak_pct, 1),
                            "probable_oom": oom_guess,
                            "pressure_evidence": [a["code"] for a in recent_pressure],
                            "pressure_detail": [{"code": a["code"], "ctx": a["context"]}
                                                for a in recent_pressure[:2]],
                            "exit_hint": "docker inspect -f '{{.State.OOMKilled}} {{.State.ExitCode}}' <container>"})
        WORKER["restart_history"] = (WORKER["restart_history"] + [{
            "ts": now, "probable_oom": oom_guess, "previous_boot": prev_boot,
            "gap_s": round(gap, 1), "peak_mem_pct": round(peak_pct, 1)}])[-20:]
        WORKER["boot_pct_max"] = 0.0
        await hub.broadcast({"type": "worker", "event": "restarted", "probable_oom": oom_guess,
                             "gap_s": round(gap, 1)})

    oom_now = int(mem.get("oom_kills") or 0)
    if oom_now > WORKER["last_oom_kills"]:
        store.add_activity("error", "worker", "OOM_KILL_DETECTED",
                           f"cgroup reports {oom_now} oom_kill(s) for this container",
                           None, {"oom_kills": oom_now, "limit_mb": mem.get("limit_mb"),
                                  "peak_mb": mem.get("peak_mb"), "pressure": mem.get("pressure")})
        await hub.broadcast({"type": "alert", "code": "ALERT_OOM_KILL", "severity": "critical",
                             "message": f"container reports {oom_now} OOM kill(s)"})
    WORKER["last_oom_kills"] = oom_now
    WORKER.update({"boot_id": payload.boot_id, "last_seen": now, "mem": mem,
                   "pid": payload.pid, "last_pct": mem.get("used_pct"),
                   "boot_pct_max": max(WORKER.get("boot_pct_max") or 0, mem.get("used_pct") or 0)})
    return {"ok": True, "restarts": WORKER["restarts"], "probable_oom": WORKER["probable_oom"]}


@app.get("/api/worker/health", tags=["health"])
def get_worker_health():
    age = time.time() - WORKER["last_seen"] if WORKER["last_seen"] else None
    return {"boot_id": WORKER["boot_id"], "pid": WORKER["pid"], "alive": bool(age is not None and age < SLO["worker_silent_s"]),
            "last_seen_age_s": round(age, 1) if age is not None else None,
            "restarts": WORKER["restarts"], "probable_oom": WORKER["probable_oom"],
            "restart_history": WORKER["restart_history"][-5:],
            "mem": WORKER["mem"], "thresholds": {"silent_s": SLO["worker_silent_s"],
                                                 "warn_pct": SLO["memory_warn_pct"],
                                                 "crit_pct": SLO["memory_crit_pct"]}}


@app.get("/api/alerts", tags=["health"])
def list_alerts():
    """Active SLO breaches right now (the same rules the watcher writes to the activity log)."""
    return {"thresholds": SLO, "active": list(ACTIVE.values()) or evaluate_slo()}


@app.get("/api/metrics", response_class=Response)
def metrics():
    """Tiny Prometheus text endpoint — enough to scrape channel health from day one."""
    status = store.list_status()
    lines: list[str] = []
    lines.append("# HELP b2_channel_up 1 when the decoder is delivering frames")
    lines.append("# TYPE b2_channel_up gauge")
    now = time.time()
    for cid, st in status.items():
        up = 1 if st.get("state") == "connected" and (now - (st.get("last_frame_ts") or 0) < 5) else 0
        lines.append(f'b2_channel_up{{camera="{cid}"}} {up}')
        lines.append(f'b2_channel_read_fps{{camera="{cid}"}} {st.get("fps") or 0}')
        lines.append(f'b2_channel_infer_ms{{camera="{cid}"}} {st.get("infer_ms") or 0}')
        lines.append(f'b2_channel_restarts_total{{camera="{cid}"}} {st.get("restarts") or 0}')
    summary = store.activity_summary()
    lines.append("# TYPE b2_verify_rejects_15m gauge")
    lines.append(f'b2_verify_rejects_15m {summary["by_code"].get("VERIFY_REJECT", 0)}')
    lines.append("# TYPE b2_frame_drops_15m gauge")
    lines.append(f'b2_frame_drops_15m {summary["by_code"].get("FRAME_DROP", 0)}')
    mem = WORKER.get("mem") or {}
    lines.append("# TYPE b2_worker_up gauge")
    lines.append(f'b2_worker_up {1 if WORKER["last_seen"] and (now - WORKER["last_seen"]) < SLO["worker_silent_s"] else 0}')
    lines.append("# TYPE b2_worker_memory_bytes gauge")
    lines.append(f'b2_worker_memory_bytes {(mem.get("rss_mb") or 0) * 1024 * 1024}')
    lines.append("# TYPE b2_worker_oom_kills_total counter")
    lines.append(f'b2_worker_oom_kills_total {WORKER["last_oom_kills"]}')
    lines.append("# TYPE b2_worker_restarts_total counter")
    lines.append(f'b2_worker_restarts_total {WORKER["restarts"]}')
    alerts = list(ACTIVE.values()) or evaluate_slo()
    lines.append("# TYPE b2_alerts_active gauge")
    lines.append(f'b2_alerts_active {len(alerts)}')
    for a in alerts:
        lines.append(f'b2_alert{{code="{a["code"]}",severity="{a["severity"]}",'
                     f'camera="{a["camera_id"] or "-"}"}} 1')
    return Response("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")


# ----------------------------------------------------------------------- zones
@app.get("/api/zones", tags=["zones"])
def list_zones(camera_id: str | None = None):
    return store.list_zones(camera_id)


@app.post("/api/zones", status_code=201)
def create_zone(payload: ZoneIn):
    if not store.get_camera(payload.camera_id):
        raise HTTPException(404, "camera not found")
    if len(payload.polygon) < 3:
        raise HTTPException(422, "polygon needs at least 3 points")
    return store.upsert_zone(payload.model_dump())


@app.delete("/api/zones/{zid}", status_code=204)
def delete_zone(zid: str):
    if not store.delete_zone(zid):
        raise HTTPException(404, "zone not found")
    return Response(status_code=204)


# ---------------------------------------------------------------------- events
@app.get("/api/events", tags=["events"])
def list_events(camera_id: str | None = None, event_type: str | None = None, limit: int = 100):
    return store.list_events(camera_id, event_type, min(max(limit, 1), 500))


@app.get("/api/events/stats", tags=["events"])
def event_stats():
    return store.event_counts()


@app.post("/api/events", status_code=201)
async def create_event(payload: EventIn):
    import base64
    import uuid as _uuid

    data = payload.model_dump()
    snap_b64 = data.pop("snapshot_b64", None)
    eid = _uuid.uuid4().hex
    if snap_b64:
        # write the image first: an event row must never point at a file that is not there
        path = SNAP_DIR / f"{eid}.jpg"
        path.write_bytes(base64.b64decode(snap_b64))
        data["snapshot"] = f"snap/{eid}.jpg"
    # note: `snapshot` is not a field of EventIn, so the path can only be the one written above --
    # a client cannot point an event at an arbitrary file
    ev = store.add_event(data, event_id=eid)
    await hub.broadcast({"type": "event", **ev})
    return ev


@app.get("/api/events/{eid}/snapshot", tags=["media"])
def event_snapshot(eid: str):
    path = SNAP_DIR / f"{eid}.jpg"
    if not path.exists():
        raise HTTPException(404, "snapshot not found")
    return FileResponse(path, media_type="image/jpeg")


@app.get("/api/events/{eid}/clip", tags=["media"])
def event_clip(eid: str):
    """The four-second annotated clip around an event, when the worker could write one."""
    ev = store.get_event(eid)
    if ev is None:
        raise HTTPException(404, "event not found")
    rel = ev.get("clip") or ""
    path = (OUT / rel) if rel else None
    if path is None or not path.exists():
        raise HTTPException(404, "no clip for this event")
    return FileResponse(path, media_type="video/mp4")


@app.get("/api/events/{eid}/evidence", tags=["events"])
def event_evidence(eid: str, window_s: float = 15.0):
    """Everything needed to judge one event later, in one call.

    The event alone says what the detector decided; the snapshot says what it saw; the activity log
    around it says whether the system was healthy at that moment (a channel that had just reconnected
    explains a lot of strange tracks). Keeping them together is the difference between an alert and an
    incident report someone can act on.
    """
    ev = store.get_event(eid)
    if ev is None:
        raise HTTPException(404, "event not found")
    ts = float(ev["ts"])
    lo, hi = ts - float(window_s), ts + float(window_s)
    rows = [a for a in store.list_activity(limit=500) if lo <= float(a["ts"]) <= hi]
    rows.sort(key=lambda a: a["ts"])
    return {
        "event": ev,
        "activity": rows,
        "window_s": float(window_s),
        "snapshot_url": f"/api/events/{eid}/snapshot" if ev.get("snapshot") else None,
        "clip_url": f"/api/events/{eid}/clip" if ev.get("clip") else None,
        "camera_frame_url": f"/api/cameras/{ev['camera_id']}/frame.jpg",
    }


# ------------------------------------------------------- live frame (MJPEG-ish)
@app.get("/api/cameras/{cid}/frame.jpg", tags=["media"])
def latest_frame(cid: str):
    """Latest analysed frame. The worker overwrites one file per camera; a rename makes it atomic."""
    path = FRAME_DIR / f"{cid}.jpg"
    if not path.exists():
        # A camera that was registered a second ago has no analysed frame yet, and the worker needs
        # about two seconds for the first one. 404 paints a broken-image icon in the console, so the
        # honest answer is 204 with no body and the console draws "waiting for the first frame".
        return Response(status_code=204)


@app.get("/api/cameras/{cid}/stream.mjpg", tags=["media"])
def mjpeg_stream(cid: str, fps: float = 5.0):
    boundary = "frame"
    gap = 1.0 / max(0.5, min(fps, 15.0))

    def gen():
        while True:
            path = FRAME_DIR / f"{cid}.jpg"
            if path.exists():
                yield (b"--" + boundary.encode() + b"\r\nContent-Type: image/jpeg\r\n" +
                       f"Content-Length: {path.stat().st_size}\r\n\r\n".encode() + path.read_bytes() + b"\r\n")
            time.sleep(gap)

    return StreamingResponse(gen(), media_type=f"multipart/x-mixed-replace; boundary={boundary}")


@app.get("/api/system", tags=["health"])
def system_info():
    """Host-level load as the container sees it. Honest note: inside a container these are
    the host counters, which is what an on-prem single-server deployment wants to watch."""
    load1 = load5 = load15 = 0.0
    try:
        load1, load5, load15 = (float(x) for x in open("/proc/loadavg").read().split()[:3])
    except Exception:
        pass
    mem_total = mem_avail = 0
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemTotal:"):
                mem_total = int(line.split()[1])
            elif line.startswith("MemAvailable:"):
                mem_avail = int(line.split()[1])
    except Exception:
        pass
    used_pct = 100.0 * (1 - mem_avail / mem_total) if mem_total else 0.0
    return {"load1": load1, "load5": load5, "load15": load15,
            "mem_total_mb": round(mem_total / 1024), "mem_available_mb": round(mem_avail / 1024),
            "mem_used_pct": round(used_pct, 1), "cpu_count": os.cpu_count()}


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    """No icon is shipped; 204 keeps the browser console free of a stray 404 while someone watches it."""
    return Response(status_code=204)


@app.get("/healthz", tags=["health"])
def healthz():
    return {"ok": True, "cameras": len(store.list_cameras()), "ws_clients": len(hub.clients)}


app.mount("/", StaticFiles(directory=os.getenv("WEB_DIR", "/srv/web"), html=True), name="web")
