"""Retention and backup. Small, boring, and the reason a box survives a year.

Run once (`python -m b2.maintenance`) or as the `maintenance` service (loops every 6 h).
Retention is deliberately conservative: the event rows are the product, the activity log is the
debug trail, and snapshots are the disk hazard.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import time
from pathlib import Path

DB = os.getenv("DB_PATH", "/out/b2.db")
OUT = Path(os.getenv("OUT_DIR", "/out"))
SNAP = OUT / "snap"
CLIPS = OUT / "clips"
BACKUPS = OUT / "backups"
ACTIVITY_DAYS = float(os.getenv("ACTIVITY_RETENTION_DAYS", "7"))
EVENT_DAYS = float(os.getenv("EVENT_RETENTION_DAYS", "90"))
SNAPSHOT_DAYS = float(os.getenv("SNAPSHOT_RETENTION_DAYS", "30"))
# Clips are the biggest thing on disk (a 4 s 512-wide mp4 is ~350 KB, and a busy lane writes one per event),
# so they get their own, shorter horizon: the snapshot alone is enough to judge most events later.
CLIP_DAYS = float(os.getenv("CLIP_RETENTION_DAYS", "14"))
BACKUP_KEEP = int(os.getenv("BACKUP_KEEP", "7"))

# Disk pressure is measured on the filesystem that holds /out, because that is the one a full disk stops.
# The two thresholds are the same shape as the memory ones (warn at 85 %, crit at 95 %) so an operator learns
# one scale, not two. A breach is written once per hour per level: a full disk must not fill the activity log.
DISK_WARN_PCT = float(os.getenv("DISK_WARN_PCT", "85"))
DISK_CRIT_PCT = float(os.getenv("DISK_CRIT_PCT", "95"))
DISK_RENOTIFY_S = float(os.getenv("DISK_RENOTIFY_S", "3600"))
_LAST_DISK_ALERT: dict[str, float] = {}
_LAST_DISK_LEVEL = "ok"


def prune(db_path: str = DB) -> dict:
    now = time.time()
    removed = {}
    con = sqlite3.connect(db_path, timeout=10)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        cur = con.execute("DELETE FROM activity WHERE ts < ?", (now - ACTIVITY_DAYS * 86400,))
        removed["activity"] = cur.rowcount
        # events older than retention: their snapshots are collected below by age, not by join
        cur = con.execute("DELETE FROM events WHERE ts < ?", (now - EVENT_DAYS * 86400,))
        removed["events"] = cur.rowcount
        con.commit()
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        con.close()

    cutoff = now - SNAPSHOT_DAYS * 86400
    files = 0
    if SNAP.is_dir():
        referenced = _referenced_snapshots(db_path)
        for path in SNAP.glob("*.jpg"):
            try:
                if path.stat().st_mtime < cutoff or path.stem not in referenced:
                    path.unlink()
                    files += 1
            except FileNotFoundError:
                pass
    removed["snapshots"] = files

    clip_cutoff = now - CLIP_DAYS * 86400
    clips = 0
    if CLIPS.is_dir():
        referenced = _referenced_clips(db_path)
        for path in CLIPS.glob("*.mp4"):
            try:
                if path.stat().st_mtime < clip_cutoff or path.name not in referenced:
                    path.unlink()
                    clips += 1
            except FileNotFoundError:
                pass
    removed["clips"] = clips
    return removed


def disk_state(path: str | Path | None = None) -> dict:
    """Used percentage of the filesystem under `/out` — the volume, not the directory.

    A volume has no size of its own, so the honest answer is the filesystem it lives on: that is the number
    that goes to 100 % and stops retention from deleting anything.
    """
    target = Path(path or OUT)
    probe = target if target.exists() else Path(".")
    usage = shutil.disk_usage(probe)
    pct = round(100.0 * usage.used / usage.total, 1) if usage.total else 0.0
    level = "crit" if pct >= DISK_CRIT_PCT else "warn" if pct >= DISK_WARN_PCT else "ok"
    return {"path": str(target), "used_pct": pct, "free_mb": round(usage.free / 1024**2, 1),
            "total_mb": round(usage.total / 1024**2, 1), "level": level}


def _log_activity(db_path: str, level: str, code: str, message: str,
                  context: dict | None = None) -> None:
    """One row in the same `activity` table the API reads, without importing the API (one writer stays true)."""
    con = sqlite3.connect(db_path, timeout=10)
    try:
        con.execute("INSERT INTO activity (ts, level, component, code, message, context) "
                    "VALUES (?,?,?,?,?,?)",
                    (time.time(), level, "maintenance", code, message,
                     json.dumps(context, ensure_ascii=False) if context else None))
        con.commit()
    finally:
        con.close()


def check_disk(db_path: str = DB, now: float | None = None, state: dict | None = None) -> dict | None:
    """Turn the disk measurement into `ALERT_DISK_WARN` / `ALERT_DISK_CRIT` rows (or a recovery row).

    Returns the alert dict when one was written, so the caller's log line says what fired. The API surfaces
    these rows through `/api/alerts`, which is why a single box without Prometheus still alerts.
    """
    global _LAST_DISK_LEVEL
    st = state or disk_state()
    now = time.time() if now is None else now

    if st["level"] == "ok":
        if _LAST_DISK_LEVEL != "ok":
            _log_activity(db_path, "info", "DISK_RECOVERED",
                          f"disk usage back to {st['used_pct']}% (below {DISK_WARN_PCT}%)", st)
            _LAST_DISK_LEVEL = "ok"
            _LAST_DISK_ALERT.clear()
        return None

    code = "ALERT_DISK_CRIT" if st["level"] == "crit" else "ALERT_DISK_WARN"
    # a change of level is news even inside the quiet window: warn -> crit must not wait an hour
    if st["level"] == _LAST_DISK_LEVEL and now - _LAST_DISK_ALERT.get(code, 0.0) < DISK_RENOTIFY_S:
        return None
    _LAST_DISK_ALERT[code] = now
    _LAST_DISK_LEVEL = st["level"]
    threshold = DISK_CRIT_PCT if st["level"] == "crit" else DISK_WARN_PCT
    message = (f"/out is {st['used_pct']}% used ({st['free_mb']} MB free) — "
               f"over the {st['level']} threshold {threshold}%")
    context = {**st, "warn_pct": DISK_WARN_PCT, "crit_pct": DISK_CRIT_PCT}
    _log_activity(db_path, "error" if st["level"] == "crit" else "warn", code, message, context)
    return {"code": code, "severity": "critical" if st["level"] == "crit" else "warning",
            "camera_id": None, "message": message, "context": context}


def _referenced_snapshots(db_path: str) -> set[str]:
    """A snapshot is kept if a surviving event row points at it; orphans are the leak."""
    out: set[str] = set()
    con = sqlite3.connect(db_path, timeout=10)
    try:
        for (snap,) in con.execute("SELECT snapshot FROM events WHERE snapshot IS NOT NULL"):
            out.add(Path(snap).stem)
    finally:
        con.close()
    return out


def _referenced_clips(db_path: str) -> set[str]:
    """Same rule as snapshots: an orphan clip is a leak, a referenced one is evidence."""
    out: set[str] = set()
    con = sqlite3.connect(db_path, timeout=10)
    try:
        for (clip,) in con.execute("SELECT clip FROM events WHERE clip IS NOT NULL"):
            out.add(Path(clip).name)
    finally:
        con.close()
    return out


def backup(db_path: str = DB) -> Path | None:
    """sqlite `.backup` (safe while writers run) then keep the last N files."""
    BACKUPS.mkdir(parents=True, exist_ok=True)
    if not Path(db_path).exists():
        return None
    dest = BACKUPS / f"b2-{time.strftime('%Y%m%d-%H%M%S')}.db"
    src = sqlite3.connect(db_path, timeout=10)
    dst = sqlite3.connect(dest)
    try:
        with dst:
            src.backup(dst)
    finally:
        src.close()
        dst.close()
    olds = sorted(BACKUPS.glob("b2-*.db"))[:-BACKUP_KEEP] if BACKUP_KEEP > 0 else []
    for old in olds:
        old.unlink(missing_ok=True)
    return dest


def report() -> dict:
    con = sqlite3.connect(DB, timeout=10)
    try:
        events = con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        activity = con.execute("SELECT COUNT(*) FROM activity").fetchone()[0]
    finally:
        con.close()
    snaps = len(list(SNAP.glob("*.jpg"))) if SNAP.is_dir() else 0
    size_mb = sum(p.stat().st_size for p in OUT.rglob("*") if p.is_file()) / 1024**2 if OUT.is_dir() else 0
    return {"events": events, "activity": activity, "snapshots": snaps,
            "out_mb": round(size_mb, 1), "backups": len(list(BACKUPS.glob("*.db")))
            if BACKUPS.is_dir() else 0}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", action="store_true", help="run forever, every --interval hours")
    ap.add_argument("--interval", type=float, default=6.0)
    ap.add_argument("--no-backup", action="store_true")
    args = ap.parse_args()
    while True:
        removed = prune()
        b = None if args.no_backup else backup()
        disk = check_disk()
        print(f"[maintenance] pruned={removed} backup={b} disk={disk or 'ok'} state={report()}", flush=True)
        if not args.loop:
            return
        time.sleep(args.interval * 3600)


if __name__ == "__main__":
    main()
