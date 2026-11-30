"""Single-host control plane: cameras, zones, events, live frames and the WebSocket feed.

The worker never touches the database; it only POSTs events and status here. That keeps one
writer (this process) and makes the worker restartable without corrupting state.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Path as PathParam, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

from .db import Store
from .meminfo import memory_state

OUT = Path(os.getenv("OUT_DIR", "/out"))
DB = os.getenv("DB_PATH", str(OUT / "b2.db"))
FRAME_DIR = OUT / "live"
SNAP_DIR = OUT / "snap"
CLIPS_DIR = OUT / "clips"

API_TOKEN = os.getenv("API_TOKEN", "").strip()
# An annotated 512-wide JPEG is ~40 KB, a full-frame one ~200 KB; 8 MB is generous for a real camera and
# small enough that one bad request cannot fill the disk.
MAX_SNAPSHOT_BYTES = int(os.getenv("MAX_SNAPSHOT_BYTES", str(8 * 1024 * 1024)))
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
    own = _self_memory()
    own_pct = own.get("used_pct") or 0
    if own_pct >= SLO["memory_warn_pct"]:
        alerts.append({"code": "ALERT_API_MEMORY_PRESSURE",
                       "severity": "critical" if own_pct >= SLO["memory_crit_pct"] else "warning",
                       "camera_id": None,
                       "message": f"api memory {own_pct:.0f}% of its limit (streams are the usual cause)",
                       "context": {"used_pct": own_pct, "streams": len(STREAMS),
                                   "limit_mb": own.get("limit_mb")}})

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

    # Disk pressure is measured by the maintenance service (it owns retention and runs the pass that can
    # clear it); this rule only surfaces the newest row so /api/alerts and the console banner include it.
    disk_rows = [a for a in store.list_activity(component="maintenance", limit=20)
                 if a["code"] in DISK_CODES]
    if disk_rows and now - disk_rows[0]["ts"] <= SLO["disk_alert_ttl_s"] \
            and disk_rows[0]["code"].startswith("ALERT_"):
        row = disk_rows[0]
        alerts.append({"code": row["code"],
                       "severity": "critical" if row["code"].endswith("CRIT") else "warning",
                       "camera_id": None, "message": row["message"],
                       "context": json.loads(row["context"]) if row["context"] else {}})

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


def _notify_alert(alert: dict) -> None:
    """Put an alert in the outbox so it reaches a phone, not just `/api/alerts`.

    Deduped per code (not per camera): one OOM kill is one message however many times the rule re-fires, and the
    row is only written on the renotify window the activity log already uses. Failure to enqueue must never
    break the watcher — the alert still exists in the API and in Prometheus.
    """
    try:
        from b2.notify import MAX_PER_DAY as _cap
        store.enqueue_notification({"id": None, "camera_id": alert.get("camera_id"), "zone_id": None,
                                    "event_type": "alert", "object_class": None, "confidence": None,
                                    "ts": time.time()},
                                   f"alert:{alert['code']}", SLO["renotify_s"], _cap,
                                   extra={"kind": "alert", "code": alert["code"],
                                          "severity": alert["severity"], "message": alert["message"],
                                          "context": alert.get("context") or {}})
    except Exception as exc:
        print(f"[notify] alert enqueue failed: {exc}", flush=True)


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
                _notify_alert(alert)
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
    {"name": "cameras", "description": "Camera registry and per-channel state. The worker polls "
                                       "`/api/plan` every CAMERA_POLL_S; nothing is configured by editing files."},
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
    servers=[{"url": "http://localhost:8090", "description": "compose default (API_PORT)"}],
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
        "[0,1] of the analysed frame. `decision` is the zone stage the worker recorded (`enter` | `dwell` | "
        "`exit`); the verify score lives in `evidence.score`, and `evidence.reasons` lists every gate that ran. Mutating calls need `X-API-Key` when `API_TOKEN` is set.\n\n"
        "Async (push) contract: `/asyncapi.yaml`."
    ),
    contact={"name": "Tran Trung Dung",
              "url": "https://github.com/lasttoss/b2-intrusion-events"},
    license_info={"name": "MIT"},
    openapi_tags=TAGS,
)

# ----------------------------------------------------------------------- auth
# Mutating calls are protected when API_TOKEN is set. Reads stay open on purpose: a browser on the
# plant LAN shows the grid without a login, and the demo is not a login screen. If the token is not
# set, that fact is written to the activity log at boot instead of being hidden.
WRITE_METHODS = {"POST", "PATCH", "PUT", "DELETE"}
OPEN_PATHS = {"/api/events", "/api/activity", "/api/worker/health", "/api/cameras"}  # worker identity


# Declared once: a by-id route that can answer 404 has to say so, or the document lies about it
# (Schemathesis caught nine of these; FastAPI only documents 200 and 422 by default).
NOT_FOUND = {404: {"description": "the requested object does not exist"}}
# Starlette answers 400 when the body is not parseable JSON at all (a NUL byte is enough). It is the
# server's real behaviour, so the contract says so instead of letting a fuzzer find it first.
BAD_BODY = {400: {"description": "the request body is not parseable JSON"}}
EVENT_BAD = {400: {"description": "the snapshot is not valid base64 or not a JPEG"},
             413: {"description": "the snapshot is larger than MAX_SNAPSHOT_BYTES"}}
NOT_FOUND_OR_BAD_BODY = {**NOT_FOUND, **BAD_BODY}
UNAUTHORIZED = {401: {"description": "API_TOKEN is set and X-API-Key is missing or wrong"}}
# Event ids are uuid4 hex; the media routes check the shape before touching the filesystem.
EID_RE = r"^[0-9a-f]{32}$"   # event ids are uuid4 hex; the shape is part of the contract


def _is_file(path: Path) -> bool:
    """`path.is_file()` that answers False instead of raising for an absurd name (ENAMETOOLONG, EINVAL)."""
    try:
        return path.is_file()
    except OSError:
        return False


# The worker names a clip `<ts>.<millis>-<camera>-<track>.mp4` and posts it as `clips/<name>`, so the dot
# belongs in the character class. No slash can match, which is what keeps a validated name in one directory;
# the resolved path is checked as well, because a name is not the only way out of a directory.
CLIP_RE = re.compile(r"^clips/[A-Za-z0-9._-]+\.mp4$")


def redact_rtsp(url: str) -> str:
    """The same URL without the userinfo: scheme, host, port and path survive, the credential does not.

    One function owns this, because two answers to "does this endpoint leak the camera password" is how
    `debug_bundle` and `/api/cameras` came to disagree. The real URL stays server-side, for the worker.
    """
    try:
        u = urlparse(url or "")
        if not u.hostname:
            return "unparsable"
        port = f":{u.port}" if u.port else ""
        return f"{u.scheme}://{u.hostname}{port}/{u.path.lstrip('/')}"
    except ValueError:                      # a port that is not a port: 99999999999, "http", ""
        return "unparsable"


def _public_camera(cam: dict) -> dict:
    """A camera row as a client may see it: every read response goes through here."""
    return {**cam, "rtsp_url": redact_rtsp(cam.get("rtsp_url") or "")}


def _clip_name_ok(rel: str | None) -> bool:
    return bool(rel) and CLIP_RE.match(rel) is not None


def _clip_rel(rel: str | None) -> str | None:
    """Keep the clip name the worker could have written, or None.

    This field arrives in a request body and used to be trusted: `../../etc/passwd` travelled from the POST
    into the FileResponse of `/api/events/{id}/clip`. Same rule as `snapshot`, whose path is server-made.
    """
    if not _clip_name_ok(rel):
        return None
    try:
        if not (OUT / rel).resolve().is_relative_to(CLIPS_DIR.resolve()):
            return None
    except OSError:
        return None
    return rel


def _clip_path(rel: str | None) -> Path | None:
    """The file a clip row points at, or None. Checked again on read: a stored row can predate the check."""
    if not _clip_name_ok(rel):
        return None
    try:
        path = (OUT / rel).resolve()
    except OSError:
        return None
    if not path.is_relative_to(CLIPS_DIR.resolve()) or not path.is_file():
        return None
    return path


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
class _Strict(BaseModel):
    """Base for every request body.

    Pydantic's lax mode coerces `true` into 1 and `"5"` into 5, so the service answered 200 to bodies its own
    OpenAPI document calls invalid: a contract that lies about what it accepts. Schemathesis found this twice
    (the worker heartbeat in `282b474`, `target_fps: true` on camera create in CI later the same night); this
    makes it one rule instead of one fix per field. Responses are unaffected — they are built by hand.
    """

    model_config = ConfigDict(strict=True)


class CameraIn(_Strict):
    name: str
    rtsp_url: str
    resolution: str | None = None
    target_fps: int = Field(5, ge=1, le=30)
    every_n: int = Field(3, ge=1, le=30)


class CameraPatch(_Strict):
    name: str | None = None
    rtsp_url: str | None = None
    resolution: str | None = None
    target_fps: int | None = Field(None, ge=1, le=30)
    every_n: int | None = Field(None, ge=1, le=30)
    enabled: int | None = None


class ZoneIn(_Strict):
    """A region of interest. Coordinates are normalized (0..1), which is why one zone definition works on a
    720p preview and a 4 MP main stream from the same camera.

    Two shapes are accepted because two are enough: a polygon (the console draws one) and a rectangle
    `[x1, y1, x2, y2]` (the quick path for a caller that only wants "this half of the frame"). A rectangle is
    stored as the equivalent four-point polygon, so the engine has one case to handle.
    """
    camera_id: str
    name: str = Field(min_length=1, max_length=64)
    # each point is [x, y] in 0..1; three points is the minimum that can enclose an area
    polygon: list[list[float]] = Field(default_factory=list, max_length=64)
    rect: list[float] | None = Field(None, min_length=4, max_length=4)
    min_frames: int = Field(3, ge=1, le=120)
    dwell_s: float = Field(3.0, ge=0, le=3600)
    cooldown_s: float = Field(8.0, ge=0, le=3600)

    @field_validator("polygon")
    @classmethod
    def _points_are_normalized(cls, v: list[list[float]]) -> list[list[float]]:
        for point in v:
            if len(point) != 2 or any(not (0.0 <= c <= 1.0) for c in point):
                raise ValueError("each point must be [x, y] with both coordinates in 0..1")
        return v

    @model_validator(mode="after")
    def _polygon_or_rectangle(self):
        if self.rect:
            x1, y1, x2, y2 = self.rect
            if any(not (0.0 <= c <= 1.0) for c in self.rect):
                raise ValueError("rect coordinates must be in 0..1")
            if x1 == x2 or y1 == y2:
                raise ValueError("rect needs a non-zero width and height")
            self.polygon = [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]
        if len(self.polygon) < 3:
            raise ValueError("a zone needs a polygon of at least three points, or a rect")
        return self


class EventIn(_Strict):
    # Bounds are not decoration: an unbounded integer overflows SQLite's INTEGER and used to surface as a
    # 500 from the insert (found by the contract fuzzer, pinned by tests/test_event_ingest.py).
    ts: float = Field(gt=0, allow_inf_nan=False)
    # The brief's mandatory `type`: this service records intrusions, so the value is fixed rather than free
    # text -- a client cannot write "test" into the event store and make the numbers meaningless.
    type: str = Field("intrusion", pattern="^intrusion$")
    camera_id: str = Field(min_length=1)
    zone_id: str | None = None
    event_type: str = Field(min_length=1, max_length=32)
    object_class: str = Field(min_length=1, max_length=32)
    confidence: float = Field(ge=0, le=1)
    frame_no: int = Field(ge=0, le=2**31 - 1)
    # Required, not optional: this endpoint is the worker's write path, and an event without a track, a
    # decision and its reasons is the thing the console cannot explain. The payload the report documents
    # marks track_id/decision/evidence as bonus; the service still refuses to store an event without them.
    track_id: int = Field(ge=-1, le=2**31 - 1)
    decision: str = Field(min_length=1, max_length=32)
    evidence: dict
    snapshot_b64: str | None = None
    # relative path written by the worker when it managed to encode the clip (clips/<name>.mp4).
    # Field ordering matters for exactly one reason: without it the payload was silently dropped by
    # pydantic, so the column stayed NULL while the mp4 files piled up on disk.
    clip: str | None = None


class NotifyResultIn(_Strict):
    """One delivery attempt. `state` is set by the notifier only for the terminal case."""
    id: str = Field(min_length=8, max_length=64)
    ok: bool
    error: str | None = None
    retry_in: float | None = Field(None, ge=0, le=86400)
    state: str | None = Field(None, pattern="^(sent|dead|pending)$")


class ActivityIn(_Strict):
    level: str = Field("info", pattern="^(debug|info|warn|error)$")
    component: str = "worker"
    code: str
    message: str
    camera_id: str | None = None
    context: dict | None = None


class WorkerHealthIn(_Strict):
    boot_id: str
    pid: StrictInt | None = None
    ts: float = 0.0
    cameras: StrictInt | None = None
    mem: dict = Field(default_factory=dict)


class StatusIn(_Strict):
    state: str
    fps: float | None = None
    infer_ms: float | None = None
    last_frame_ts: float | None = None
    restarts: int | None = None
    uptime_start: float | None = None
    last_error: str | None = None


# ------------------------------------------------------------------- websocket
# Open MJPEG tiles. The console opens one per camera, and each one is a generator holding a frame in memory, so
# the number is the honest proxy for "how much of the API's memory is other people's browsers".
STREAMS: set[str] = set()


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
def _cameras_with_status() -> list[dict]:
    """The registry merged with the state the worker posts, in the one shape both views below share."""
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


@app.get("/api/cameras", tags=["cameras"])
def list_cameras():
    """Every registered camera with its connection state, read FPS and last error.

    `rtsp_url` comes back without the userinfo: a camera URL carries a credential and this read is open by
    design. The worker's plan, which does need the real URL to open the stream, is `/api/plan`.
    """
    return [_public_camera(cam) for cam in _cameras_with_status()]


@app.get("/api/plan", tags=["cameras"], responses=UNAUTHORIZED)
def worker_plan(request: Request):
    """The worker's plan: the same rows with the real RTSP URLs it has to open, polled every CAMERA_POLL_S.

    The only read route that carries camera credentials, so the only one gated when API_TOKEN is set: with a
    token in force, an unauthenticated caller gets the redacted view from `/api/cameras` and no more.
    """
    if API_TOKEN and request.headers.get("x-api-key") != API_TOKEN:
        raise HTTPException(401, "missing or wrong X-API-Key")
    return _cameras_with_status()


@app.get("/api/cameras/{cid}", tags=["cameras"], responses=NOT_FOUND)
def get_camera(cid: str):
    """One camera by id, with a redacted `rtsp_url` for the same reason as the list."""
    cam = store.get_camera(cid)
    if not cam:
        raise HTTPException(404, "camera not found")
    return _public_camera(cam)


@app.post("/api/cameras", status_code=201, tags=["cameras"], responses=BAD_BODY)
def create_camera(payload: CameraIn):
    """Register a camera. Idempotent on rtsp_url: the same address twice returns the existing row instead of a duplicate."""
    return _public_camera(store.create_camera(payload.name, payload.rtsp_url, payload.resolution,
                                              payload.target_fps, payload.every_n))


@app.patch("/api/cameras/{cid}", tags=["cameras"], responses=NOT_FOUND_OR_BAD_BODY)
def patch_camera(cid: str, payload: CameraPatch):
    """Change a camera's stride, target FPS, name or enabled flag without re-registering it."""
    if not store.get_camera(cid):
        raise HTTPException(404, "camera not found")
    return _public_camera(store.update_camera(cid, payload.model_dump(exclude_none=True)))


@app.delete("/api/cameras/{cid}", status_code=204, tags=["cameras"], responses=NOT_FOUND)
def delete_camera(cid: str):
    """Remove a camera and its zones. Stored events stay: they are the record of what happened."""
    if not store.delete_camera(cid):
        raise HTTPException(404, "camera not found")
    return Response(status_code=204)


@app.post("/api/cameras/{cid}/status", tags=["health"], responses=NOT_FOUND_OR_BAD_BODY)
async def post_status(cid: str, payload: StatusIn):
    """Internal: a reader reports a connection-state change, which feeds the ledger and the channel alerts."""
    if not store.get_camera(cid):
        raise HTTPException(404, "camera not found")
    store.set_status(cid, payload.state, payload.fps, payload.infer_ms, payload.last_frame_ts,
                     payload.restarts, payload.uptime_start, payload.last_error)
    await hub.broadcast({"type": "status", "camera_id": cid, **payload.model_dump()})
    return {"ok": True}


# -------------------------------------------------------------------- activity
@app.post("/api/activity", status_code=201, tags=["activity"], responses=BAD_BODY)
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
    """The activity ledger, newest first, filterable by level, component, camera and code."""
    return store.list_activity(level, component, camera_id, code, limit)


@app.get("/api/activity/summary", tags=["activity"])
def activity_summary(window_s: int = 900):
    """Counts per level and per code in a window: what the console banner reads."""
    return store.activity_summary(min(max(window_s, 60), 86400))


@app.get("/api/debug/bundle", tags=["health"])
async def debug_bundle(activity_limit: int = 300):
    """Everything an on-call engineer needs to hand over a problem without SSH.

    Deliberately contains no secrets: RTSP URLs go through `redact_rtsp`, because camera credentials live in
    URLs and a support bundle gets pasted into tickets.
    """
    cameras = []
    status = store.list_status()
    for cam in store.list_cameras():
        st = status.get(cam["id"], {})
        cameras.append({"id": cam["id"], "name": cam["name"], "rtsp": redact_rtsp(cam["rtsp_url"]),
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
# A disk row is written once an hour while the volume stays over a threshold and once when it recovers, so the
# TTL only has to outlive one maintenance interval (6 h) plus slack, not the whole incident.
SLO["disk_alert_ttl_s"] = 12 * 3600.0
DISK_CODES = ("ALERT_DISK_WARN", "ALERT_DISK_CRIT", "DISK_RECOVERED")


@app.post("/api/worker/health", tags=["health"], responses=BAD_BODY)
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
    """Last heartbeat, its age, and whether the worker counts as alive."""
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


@app.get("/api/notify/pending", tags=["notify"])
def notify_pending(limit: int = Query(20, ge=1, le=200)):
    """Internal: outbox rows whose next attempt is due. The notifier is the only caller."""
    items = store.due_notifications(limit)
    return {"items": items, "stats": store.notification_stats()}


@app.post("/api/notify/result", tags=["notify"], responses=NOT_FOUND_OR_BAD_BODY)
def notify_result(payload: NotifyResultIn):
    """Internal: the notifier reports one attempt, so the retry ladder and the dead letter live in the DB."""
    row = store.record_delivery(payload.id, payload.ok, payload.error,
                                payload.retry_in, payload.state)
    if row is None:
        raise HTTPException(404, "notification not found")
    level = "info" if payload.ok else ("error" if payload.state == "dead" else "warn")
    store.add_activity(level, "notify",
                       "NOTIFY_SENT" if payload.ok else ("NOTIFY_DEAD" if payload.state == "dead"
                                                         else "NOTIFY_RETRY"),
                       f"{row['dedupe_key']} attempts={row['attempts']}"
                       + (f" error={payload.error[:120]}" if payload.error else ""),
                       None, {"attempts": row["attempts"], "state": row["state"]})
    return row


@app.get("/api/notify/stats", tags=["notify"])
def notify_stats():
    """Queue depth per state, for the console banner and for the report's reliability section."""
    return store.notification_stats()


def _self_memory() -> dict:
    """This process's own cgroup memory. The API is not the OOM risk the worker is — no model, no decoders — but
    it is not immune either: every open console tab holds a 5 fps MJPEG stream and every evidence request a file
    handle, so "the api cannot be killed" is an assumption worth measuring instead of believing."""
    try:
        return memory_state()
    except Exception:                     # a kernel without cgroup v2 should not break /api/metrics
        return {}


def _disk_used_pct() -> float:
    """Used percentage of the volume holding `/out`, the same measurement maintenance alerts on."""
    from .maintenance import disk_state           # local: api must import without the maintenance module
    try:
        return disk_state(OUT)["used_pct"]
    except OSError:                                # a missing mount must not break the scrape
        return 0.0


@app.get("/api/metrics", response_class=Response, tags=["health"])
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
    lines.append("# TYPE b2_worker_memory_pct gauge")
    lines.append(f'b2_worker_memory_pct {mem.get("used_pct") or 0}')
    own = _self_memory()
    lines.append("# HELP b2_api_memory_bytes the API's own cgroup RSS")
    lines.append("# TYPE b2_api_memory_bytes gauge")
    lines.append(f'b2_api_memory_bytes {(own.get("rss_mb") or 0) * 1024 * 1024}')
    lines.append("# TYPE b2_api_memory_pct gauge")
    lines.append(f'b2_api_memory_pct {own.get("used_pct") or 0}')
    lines.append("# HELP b2_api_memory_limit_bytes 0 when the container has no memory limit, in which case the "
                 "percentage above is 0 by definition and the alert cannot fire")
    lines.append("# TYPE b2_api_memory_limit_bytes gauge")
    lines.append(f'b2_api_memory_limit_bytes {(own.get("limit_mb") or 0) * 1024 * 1024}')
    lines.append("# TYPE b2_api_streams gauge")
    lines.append(f"b2_api_streams {len(STREAMS)}")
    lines.append("# TYPE b2_events_total gauge")
    lines.append(f'b2_events_total {sum(store.event_counts()["by_type"].values())}')
    lines.append("# TYPE b2_disk_used_pct gauge")
    lines.append(f'b2_disk_used_pct{{volume="out"}} {_disk_used_pct()}')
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
    """RoI polygons, optionally for a single camera."""
    return store.list_zones(camera_id)


@app.post("/api/zones", status_code=201, tags=["zones"], responses=NOT_FOUND_OR_BAD_BODY)
def create_zone(payload: ZoneIn):
    """Add a RoI to a camera. Polygon points are **normalized** (0..1 of width and height), so a zone survives a
    resolution change; min_frames, dwell_s and cooldown_s decide how patient the state machine is."""
    if not store.get_camera(payload.camera_id):
        raise HTTPException(404, "camera not found")
    if len(payload.polygon) < 3:
        raise HTTPException(422, "polygon needs at least 3 points")
    return store.upsert_zone(payload.model_dump())


@app.delete("/api/zones/{zid}", status_code=204, tags=["zones"], responses=NOT_FOUND)
def delete_zone(zid: str):
    """Remove a RoI. Events already recorded keep their zone id."""
    if not store.delete_zone(zid):
        raise HTTPException(404, "zone not found")
    return Response(status_code=204)


# ---------------------------------------------------------------------- events
@app.get("/api/events", tags=["events"])
def list_events(camera_id: str | None = None, event_type: str | None = None, limit: int = 100):
    """The event store, newest first, filtered by camera, event type and time window."""
    return store.list_events(camera_id, event_type, min(max(limit, 1), 500))


@app.get("/api/events/stats", tags=["events"])
def event_stats():
    """Counts per event type and per object class."""
    return store.event_counts()


@app.post("/api/events", status_code=201, tags=["events"], responses={**BAD_BODY, **EVENT_BAD})
async def create_event(payload: EventIn):
    """Internal: the worker posts one verified event with its snapshot and clip names."""
    import base64
    import binascii
    import uuid as _uuid

    data = payload.model_dump()
    snap_b64 = data.pop("snapshot_b64", None)
    eid = _uuid.uuid4().hex
    if snap_b64:
        # A malformed snapshot used to be a 500 from deep inside the base64 module; the worker's own
        # upload is trusted, but the endpoint is reachable by anyone with the token, so it validates.
        try:
            raw = base64.b64decode(snap_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(400, f"snapshot_b64 is not valid base64: {exc}") from exc
        if len(raw) > MAX_SNAPSHOT_BYTES:
            raise HTTPException(413, f"snapshot is larger than {MAX_SNAPSHOT_BYTES} bytes")
        if not raw.startswith(b"\xff\xd8"):
            raise HTTPException(400, "snapshot_b64 is not a JPEG (magic bytes missing)")
        # write the image first: an event row must never point at a file that is not there
        path = SNAP_DIR / f"{eid}.jpg"
        path.write_bytes(raw)
        data["snapshot"] = f"snap/{eid}.jpg"
    # note: `snapshot` is not a field of EventIn, so the path can only be the one written above --
    # a client cannot point an event at an arbitrary file
    # the response shape must not depend on whether a snapshot existed: a caller reading `snapshot` gets
    # null instead of a KeyError
    data.setdefault("snapshot", None)
    # `clip` is the one path a client supplies, and it used to be joined straight onto OUT and served by a
    # FileResponse. Only the name the worker writes survives; anything else is dropped, as an unknown
    # `snapshot` always was.
    data["clip"] = _clip_rel(data.get("clip"))
    ev = store.add_event(data, event_id=eid)
    await hub.broadcast({"type": "event", **ev})
    # The outbox row is written after the event row, inside the same request: if the process dies between
    # them we lose a notification, never an event, and that is the direction the trade-off has to fail in.
    try:
        from b2.notify import COALESCE_S, MAX_PER_DAY, dedupe_key
        store.enqueue_notification(ev, dedupe_key(ev), COALESCE_S, MAX_PER_DAY)
    except Exception as exc:            # a notification problem must never reject an event
        print(f"[notify] enqueue failed: {exc}", flush=True)
    return ev


@app.get("/api/events/{eid}/snapshot", tags=["media"], responses=NOT_FOUND)
def event_snapshot(eid: str = PathParam(..., pattern=EID_RE)):
    """Annotated JPEG of the moment the event fired."""
    ev = store.get_event(eid)
    rel = (ev or {}).get("snapshot") or ""
    path = (OUT / rel) if rel else SNAP_DIR / f"{eid}.jpg"
    if not ev or not path.is_file():
        raise HTTPException(404, "snapshot not found")
    return FileResponse(path, media_type="image/jpeg")


@app.get("/api/events/{eid}/clip", tags=["media"], responses=NOT_FOUND)
def event_clip(eid: str = PathParam(..., pattern=EID_RE)):
    """The four-second annotated clip around an event, when the worker could write one."""
    ev = store.get_event(eid)
    if ev is None:
        raise HTTPException(404, "event not found")
    path = _clip_path(ev.get("clip"))
    if path is None:
        raise HTTPException(404, "no clip for this event")
    return FileResponse(path, media_type="video/mp4")


@app.get("/api/events/{eid}/evidence", tags=["events"], responses=NOT_FOUND)
def event_evidence(eid: str = PathParam(..., pattern=EID_RE), window_s: float = 15.0):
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
@app.get("/api/cameras/{cid}/frame.jpg", tags=["media"],
         responses={
             200: {"description": "JPEG of the last analysed frame",
                   "content": {"image/jpeg": {}}},
             204: {"description": "the camera exists but has not produced an analysed frame yet"},
         },
         response_class=Response)
def latest_frame(cid: str):
    """Latest analysed frame. The worker overwrites one file per camera; a rename makes it atomic."""
    path = FRAME_DIR / f"{cid}.jpg"
    # A camera registered a second ago has no analysed frame yet and the worker needs about two seconds
    # for the first one. 404 paints a broken-image icon in the console, so the honest answer is 204 with
    # no body and the console draws "waiting for the first frame". An absurd camera id gets the same
    # answer instead of a 500 from the filesystem.
    if not _is_file(path):
        return Response(status_code=204)
    return FileResponse(path, media_type="image/jpeg")


@app.get("/api/cameras/{cid}/stream.mjpg", tags=["media"])
def mjpeg_stream(cid: str, fps: float = 5.0):
    """multipart/x-mixed-replace stream for the console tile."""
    boundary = "frame"
    gap = 1.0 / max(0.5, min(fps, 15.0))

    def gen():
        token = f"{cid}:{id(gen)}"
        STREAMS.add(token)
        try:
            while True:
                path = FRAME_DIR / f"{cid}.jpg"
                if _is_file(path):
                    yield (b"--" + boundary.encode() + b"\r\nContent-Type: image/jpeg\r\n" +
                           f"Content-Length: {path.stat().st_size}\r\n\r\n".encode() + path.read_bytes() + b"\r\n")
                time.sleep(gap)
        finally:
            STREAMS.discard(token)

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


def _asyncapi_file() -> Path | None:
    """Where `docs/asyncapi.yaml` lives: repo checkout first, then the path the image copies it to."""
    here = Path(__file__).resolve()
    candidates = []
    configured = os.getenv("ASYNCAPI_PATH", "").strip()
    if configured:
        candidates.append(Path(configured))
    candidates += [here.parents[2] / "docs" / "asyncapi.yaml",     # app/b2/api.py -> <repo>/docs
                   here.parents[1] / "docs" / "asyncapi.yaml"]     # /srv/b2/api.py -> /srv/docs
    return next((path for path in candidates if path.is_file()), None)


@app.get("/asyncapi.yaml", include_in_schema=False, response_class=Response)
def asyncapi_contract():
    """The push contract (WebSocket feed + notification webhook) as YAML.

    Swagger UI cannot render AsyncAPI, so the info description links here instead of pretending the REST
    document covers the socket. Serving the committed file is what turns that link from a 404 into a spec.
    """
    path = _asyncapi_file()
    if path is None:
        raise HTTPException(404, "asyncapi.yaml is not shipped in this image")
    return Response(path.read_text(encoding="utf-8"), media_type="application/yaml")


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    """No icon is shipped; 204 keeps the browser console free of a stray 404 while someone watches it."""
    return Response(status_code=204)


@app.get("/healthz", tags=["health"])
def healthz():
    """Liveness plus a one-line reason when something is wrong, for a load balancer or a cron probe."""
    return {"ok": True, "cameras": len(store.list_cameras()), "ws_clients": len(hub.clients),
            "streams": len(STREAMS)}


app.mount("/", StaticFiles(directory=os.getenv("WEB_DIR", "/srv/web"), html=True), name="web")
