"""SQLite storage. One writer on the request path: the API process.

The worker holds no database handle at all -- it POSTs events and state, so a detection burst can never fight
the console for the write lock. `maintenance` connects on a timer (prune + backup) with SQLite's busy timeout,
which is the one deliberate exception and the reason that pass is `Nice=10`/idle-IO under systemd.
"""
from __future__ import annotations

import json
import math
import sqlite3
import time
import uuid
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS cameras (
    id           TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    rtsp_url     TEXT NOT NULL,
    resolution   TEXT,
    target_fps   INTEGER NOT NULL DEFAULT 5,
    every_n      INTEGER NOT NULL DEFAULT 3,
    enabled      INTEGER NOT NULL DEFAULT 1,
    created_at   REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS zones (
    id           TEXT PRIMARY KEY,
    camera_id    TEXT NOT NULL REFERENCES cameras(id) ON DELETE CASCADE,
    name         TEXT NOT NULL,
    polygon      TEXT NOT NULL,
    min_frames   INTEGER NOT NULL DEFAULT 3,
    dwell_s      REAL NOT NULL DEFAULT 3.0,
    cooldown_s   REAL NOT NULL DEFAULT 8.0
);
CREATE TABLE IF NOT EXISTS notifications (
    id            TEXT PRIMARY KEY,
    dedupe_key    TEXT NOT NULL,
    event_id      TEXT,
    payload       TEXT NOT NULL,
    attempts      INTEGER NOT NULL DEFAULT 0,
    next_try_ts   REAL NOT NULL,
    state         TEXT NOT NULL DEFAULT 'pending',
    last_error    TEXT,
    created_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS notifications_due ON notifications(state, next_try_ts);
CREATE TABLE IF NOT EXISTS events (
    id           TEXT PRIMARY KEY,
    ts           REAL NOT NULL,
    -- the event category every consumer expects ("intrusion"). Kept separate from event_type, which is the
    -- state-machine stage (enter/dwell/exit): one is what happened, the other is how far it got.
    type         TEXT NOT NULL DEFAULT 'intrusion',
    camera_id    TEXT NOT NULL,
    zone_id      TEXT,
    event_type   TEXT NOT NULL,
    object_class TEXT NOT NULL,
    confidence   REAL NOT NULL,
    frame_no     INTEGER NOT NULL,
    track_id     INTEGER NOT NULL,
    decision     TEXT NOT NULL,
    evidence     TEXT NOT NULL,
    snapshot     TEXT,
    clip         TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts DESC);
CREATE INDEX IF NOT EXISTS idx_events_cam ON events(camera_id, ts DESC);
CREATE TABLE IF NOT EXISTS activity (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           REAL NOT NULL,
    level        TEXT NOT NULL,           -- debug | info | warn | error
    component    TEXT NOT NULL,           -- worker | api | rtsp | verify | store
    camera_id    TEXT,
    code         TEXT NOT NULL,           -- CHANNEL_CONNECTED, FRAME_DROP, VERIFY_REJECT, ...
    message      TEXT NOT NULL,
    context      TEXT
);
CREATE INDEX IF NOT EXISTS idx_activity_ts ON activity(ts DESC);
CREATE INDEX IF NOT EXISTS idx_activity_code ON activity(code, ts DESC);
CREATE TABLE IF NOT EXISTS channel_status (
    camera_id     TEXT PRIMARY KEY,
    state         TEXT NOT NULL,
    last_frame_ts REAL,
    fps           REAL,
    infer_ms      REAL,
    restarts      INTEGER NOT NULL DEFAULT 0,
    uptime_start  REAL,
    last_error    TEXT,
    updated_at    REAL NOT NULL
);
"""


def _event_out(d: dict) -> dict:
    """One shape for both the list and the single-event reads.

    `ts` stays the float seconds the whole codebase sorts and filters on; `ts_ms` is the same instant as the
    integer millisecond timestamp the event contract asks for, so a consumer never has to guess the unit.
    """
    d["evidence"] = json.loads(d["evidence"] or "{}")
    ts = float(d["ts"]) if d.get("ts") is not None else None
    # A row can hold a fuzzed or legacy timestamp; converting an infinite or absurd one to an integer raises.
    # None is the honest answer there -- the caller sees "no millisecond form" instead of a 500.
    d["ts_ms"] = int(round(ts * 1000)) if ts is not None and math.isfinite(ts) and abs(ts) < 1e14 else None
    return d


class Store:
    def __init__(self, path: str):
        self.path = path

    @contextmanager
    def conn(self):
        con = sqlite3.connect(self.path, timeout=10)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA foreign_keys=ON")
        try:
            yield con
            con.commit()
        finally:
            con.close()

    def init(self) -> None:
        with self.conn() as con:
            con.executescript(SCHEMA)
            cols = {r["name"] for r in con.execute("PRAGMA table_info(events)")}
            for col, ddl in (("clip", "TEXT"), ("type", "TEXT NOT NULL DEFAULT 'intrusion'")):
                if col not in cols:                      # forward migration for an existing volume
                    con.execute(f"ALTER TABLE events ADD COLUMN {col} {ddl}")

    # ---- cameras
    def list_cameras(self, only_enabled: bool = False) -> list[dict]:
        q = "SELECT * FROM cameras" + (" WHERE enabled=1" if only_enabled else "") + " ORDER BY created_at"
        with self.conn() as con:
            return [dict(r) for r in con.execute(q)]

    def get_camera(self, cid: str) -> dict | None:
        with self.conn() as con:
            row = con.execute("SELECT * FROM cameras WHERE id=?", (cid,)).fetchone()
            return dict(row) if row else None

    def create_camera(self, name: str, rtsp_url: str, resolution: str | None,
                      target_fps: int, every_n: int) -> dict:
        cid = uuid.uuid4().hex[:12]
        with self.conn() as con:
            con.execute("INSERT INTO cameras VALUES (?,?,?,?,?,?,?,?)",
                        (cid, name, rtsp_url, resolution, target_fps, every_n, 1, time.time()))
        return self.get_camera(cid)

    def update_camera(self, cid: str, fields: dict) -> dict | None:
        allowed = {k: v for k, v in fields.items()
                   if k in {"name", "rtsp_url", "resolution", "target_fps", "every_n", "enabled"}}
        if not allowed:
            return self.get_camera(cid)
        sets = ", ".join(f"{k}=?" for k in allowed)
        with self.conn() as con:
            con.execute(f"UPDATE cameras SET {sets} WHERE id=?", (*allowed.values(), cid))
        return self.get_camera(cid)

    def delete_camera(self, cid: str) -> bool:
        with self.conn() as con:
            cur = con.execute("DELETE FROM cameras WHERE id=?", (cid,))
            return cur.rowcount > 0

    # ---- zones
    def list_zones(self, camera_id: str | None = None) -> list[dict]:
        q = "SELECT * FROM zones" + (" WHERE camera_id=?" if camera_id else "")
        args = (camera_id,) if camera_id else ()
        with self.conn() as con:
            out = []
            for r in con.execute(q, args):
                d = dict(r)
                d["polygon"] = json.loads(d["polygon"])
                out.append(d)
            return out

    def upsert_zone(self, payload: dict) -> dict:
        zid = payload.get("id") or uuid.uuid4().hex[:12]
        poly = json.dumps(payload["polygon"])
        with self.conn() as con:
            con.execute("""INSERT INTO zones (id,camera_id,name,polygon,min_frames,dwell_s,cooldown_s)
                           VALUES (?,?,?,?,?,?,?)
                           ON CONFLICT(id) DO UPDATE SET name=excluded.name, polygon=excluded.polygon,
                           min_frames=excluded.min_frames, dwell_s=excluded.dwell_s,
                           cooldown_s=excluded.cooldown_s""",
                        (zid, payload["camera_id"], payload["name"], poly,
                         payload.get("min_frames", 3), payload.get("dwell_s", 3.0),
                         payload.get("cooldown_s", 8.0)))
        return next(z for z in self.list_zones(payload["camera_id"]) if z["id"] == zid)

    def delete_zone(self, zid: str) -> bool:
        with self.conn() as con:
            return con.execute("DELETE FROM zones WHERE id=?", (zid,)).rowcount > 0

    # ---- notifications: the event is the truth, a delivery is one attempt at telling someone
    def enqueue_notification(self, ev: dict, dedupe_key: str, coalesce_s: float,
                             max_per_day: int, now: float | None = None,
                             extra: dict | None = None) -> dict | None:
        """Add a delivery unless one for the same key is already waiting, or the daily cap is reached.

        Coalescing is what keeps a busy lane from sending forty messages: within the window the first
        message stands and the rest only bump its count, so an operator sees "12 events" instead of 12
        notifications. Returns None when the message was dropped on purpose.
        """
        now = time.time() if now is None else now
        with self.conn() as con:
            pending = con.execute(
                "SELECT * FROM notifications WHERE dedupe_key=? AND state='pending' AND created_at>=? "
                "ORDER BY created_at DESC LIMIT 1", (dedupe_key, now - coalesce_s)).fetchone()
            if pending:
                row = dict(pending)
                payload = json.loads(row["payload"])
                payload["coalesced"] = int(payload.get("coalesced", 1)) + 1
                payload["latest_event_id"] = ev.get("id")
                con.execute("UPDATE notifications SET payload=?, event_id=? WHERE id=?",
                            (json.dumps(payload, ensure_ascii=False), ev.get("id"), row["id"]))
                return dict(row, payload=json.dumps(payload, ensure_ascii=False), coalesced=True)
            sent_today = con.execute(
                "SELECT COUNT(*) FROM notifications WHERE dedupe_key=? AND created_at>=?",
                (dedupe_key, now - 86400)).fetchone()[0]
            if max_per_day and sent_today >= max_per_day:
                return None
            nid = uuid.uuid4().hex
            payload = {"event_id": ev.get("id"), "latest_event_id": ev.get("id"), "coalesced": 1,
                       "camera_id": ev.get("camera_id"), "zone_id": ev.get("zone_id"),
                       "event_type": ev.get("event_type"), "object_class": ev.get("object_class"),
                       "confidence": ev.get("confidence"), "ts": ev.get("ts")}
            # An alert is not an event: it carries a code, a severity, a message and the numbers behind them.
            # `extra` is what puts that into the outbox row so the notifier can render a cause, not a headline.
            if extra:
                payload.update(extra)
            con.execute(
                "INSERT INTO notifications (id,dedupe_key,event_id,payload,next_try_ts,created_at) "
                "VALUES (?,?,?,?,?,?)",
                (nid, dedupe_key, ev.get("id"), json.dumps(payload, ensure_ascii=False), now, now))
            return {"id": nid, "dedupe_key": dedupe_key, "event_id": ev.get("id"),
                    "payload": json.dumps(payload, ensure_ascii=False), "attempts": 0,
                    "state": "pending", "coalesced": False}

    def due_notifications(self, limit: int = 20, now: float | None = None) -> list[dict]:
        now = time.time() if now is None else now
        with self.conn() as con:
            rows = con.execute(
                "SELECT * FROM notifications WHERE state='pending' AND next_try_ts<=? "
                "ORDER BY next_try_ts LIMIT ?", (now, limit)).fetchall()
            return [dict(r) for r in rows]

    def record_delivery(self, nid: str, ok: bool, error: str | None = None,
                        retry_in: float | None = None, state: str | None = None,
                        now: float | None = None) -> dict | None:
        now = time.time() if now is None else now
        with self.conn() as con:
            row = con.execute("SELECT * FROM notifications WHERE id=?", (nid,)).fetchone()
            if row is None:
                return None
            attempts = int(row["attempts"]) + 1
            new_state = state or ("sent" if ok else "pending")
            next_try = now if ok else now + (retry_in or 0)
            con.execute("UPDATE notifications SET attempts=?, state=?, next_try_ts=?, last_error=? WHERE id=?",
                        (attempts, new_state, next_try, None if ok else (error or "")[:500], nid))
            out = dict(row, attempts=attempts, state=new_state, next_try_ts=next_try,
                       last_error=None if ok else error)
            return out

    def notification_stats(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        with self.conn() as con:
            counts = {state: n for state, n in con.execute(
                "SELECT state, COUNT(*) FROM notifications GROUP BY state")}
            last24 = con.execute("SELECT COUNT(*) FROM notifications WHERE created_at>=?",
                                 (now - 86400,)).fetchone()[0]
        return {"by_state": counts, "last_24h": last24}

    # ---- events
    def add_event(self, ev: dict, event_id: str | None = None) -> dict:
        eid = event_id or uuid.uuid4().hex
        with self.conn() as con:
            con.execute("""INSERT INTO events (id,ts,type,camera_id,zone_id,event_type,object_class,
                           confidence,frame_no,track_id,decision,evidence,snapshot,clip)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (eid, ev["ts"], ev.get("type") or "intrusion", ev["camera_id"], ev.get("zone_id"),
                         ev["event_type"], ev["object_class"], ev["confidence"], ev["frame_no"],
                         ev["track_id"], ev["decision"], json.dumps(ev["evidence"], ensure_ascii=False),
                         ev.get("snapshot"), ev.get("clip")))
        out = dict(ev, id=eid)
        return out

    def list_events(self, camera_id: str | None = None, event_type: str | None = None,
                    limit: int = 100) -> list[dict]:
        where, args = [], []
        if camera_id:
            where.append("camera_id=?")
            args.append(camera_id)
        if event_type:
            where.append("event_type=?")
            args.append(event_type)
        q = ("SELECT e.*, z.name AS zone_name FROM events e LEFT JOIN zones z ON z.id = e.zone_id"
             + (" WHERE " + " AND ".join(f"e.{w}" for w in where) if where else "")
             + " ORDER BY e.ts DESC LIMIT ?")
        args.append(limit)
        with self.conn() as con:
            return [_event_out(dict(r)) for r in con.execute(q, args)]

    def get_event(self, event_id: str) -> dict | None:
        with self.conn() as con:
            row = con.execute(
                "SELECT e.*, z.name AS zone_name FROM events e LEFT JOIN zones z ON z.id = e.zone_id"
                " WHERE e.id=?", (event_id,)).fetchone()
        if row is None:
            return None
        return _event_out(dict(row))

    def event_counts(self) -> dict:
        with self.conn() as con:
            by_type = {r[0]: r[1] for r in con.execute(
                "SELECT event_type, COUNT(*) FROM events GROUP BY 1")}
            by_class = {r[0]: r[1] for r in con.execute(
                "SELECT object_class, COUNT(*) FROM events GROUP BY 1")}
        return {"by_type": by_type, "by_class": by_class}

    # ---- activity log: the operational record an on-call engineer reads first
    def add_activity(self, level: str, component: str, code: str, message: str,
                     camera_id: str | None = None, context: dict | None = None) -> int:
        with self.conn() as con:
            cur = con.execute(
                "INSERT INTO activity (ts, level, component, camera_id, code, message, context) "
                "VALUES (?,?,?,?,?,?,?)",
                (time.time(), level, component, camera_id, code, message,
                 json.dumps(context, ensure_ascii=False) if context else None))
            return cur.lastrowid

    def list_activity(self, level: str | None = None, component: str | None = None,
                      camera_id: str | None = None, code: str | None = None,
                      limit: int = 200) -> list[dict]:
        where, args = [], []
        if level:
            where.append("level=?")
            args.append(level)
        if component:
            where.append("component=?")
            args.append(component)
        if camera_id:
            where.append("camera_id=?")
            args.append(camera_id)
        if code:
            where.append("code=?")
            args.append(code)
        q = ("SELECT * FROM activity" + (" WHERE " + " AND ".join(where) if where else "")
             + " ORDER BY ts DESC LIMIT ?")
        args.append(min(max(limit, 1), 1000))
        with self.conn() as con:
            return [dict(r) for r in con.execute(q, args)]

    def activity_summary(self, window_s: float = 900) -> dict:
        """Counts an operator needs on one screen: last 15 minutes, by level and by code."""
        since = time.time() - window_s
        with self.conn() as con:
            by_level = {r[0]: r[1] for r in con.execute(
                "SELECT level, COUNT(*) FROM activity WHERE ts >= ? GROUP BY 1", (since,))}
            by_code = {r[0]: r[1] for r in con.execute(
                "SELECT code, COUNT(*) FROM activity WHERE ts >= ? GROUP BY 1 ORDER BY 2 DESC",
                (since,))}
            last_error = con.execute(
                "SELECT ts, code, message FROM activity WHERE level IN ('warn','error') "
                "ORDER BY ts DESC LIMIT 1").fetchone()
        return {"window_s": window_s, "by_level": by_level, "by_code": by_code,
                "last_warning": dict(last_error) if last_error else None}

    # ---- channel status
    def set_status(self, camera_id: str, state: str, fps: float | None = None,
                   infer_ms: float | None = None, last_frame_ts: float | None = None,
                   restarts: int | None = None, uptime_start: float | None = None,
                   last_error: str | None = None) -> None:
        now = time.time()
        with self.conn() as con:
            cur = con.execute("SELECT restarts, uptime_start FROM channel_status WHERE camera_id=?",
                              (camera_id,)).fetchone()
            r0 = cur["restarts"] if cur else 0
            u0 = cur["uptime_start"] if cur else None
            con.execute("""INSERT INTO channel_status (camera_id,state,last_frame_ts,fps,infer_ms,
                             restarts,uptime_start,last_error,updated_at)
                           VALUES (?,?,?,?,?,?,?,?,?)
                           ON CONFLICT(camera_id) DO UPDATE SET state=excluded.state,
                             last_frame_ts=COALESCE(excluded.last_frame_ts, channel_status.last_frame_ts),
                             fps=COALESCE(excluded.fps, channel_status.fps),
                             infer_ms=COALESCE(excluded.infer_ms, channel_status.infer_ms),
                             restarts=COALESCE(excluded.restarts, channel_status.restarts),
                             uptime_start=COALESCE(excluded.uptime_start, channel_status.uptime_start),
                             last_error=excluded.last_error, updated_at=excluded.updated_at""",
                        (camera_id, state, last_frame_ts, fps, infer_ms,
                         r0 if restarts is None else restarts,
                         u0 if uptime_start is None else uptime_start, last_error, now))

    def list_status(self) -> dict[str, dict]:
        with self.conn() as con:
            return {r["camera_id"]: dict(r) for r in con.execute("SELECT * FROM channel_status")}
