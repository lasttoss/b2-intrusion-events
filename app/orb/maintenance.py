"""Retention and backup. Small, boring, and the reason a box survives a year.

Run once (`python -m b2.maintenance`) or as the `maintenance` service (loops every 6 h).
Retention is deliberately conservative: the event rows are the product, the activity log is the
debug trail, and snapshots are the disk hazard.
"""
from __future__ import annotations

import argparse
import os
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
        print(f"[maintenance] pruned={removed} backup={b} state={report()}", flush=True)
        if not args.loop:
            return
        time.sleep(args.interval * 3600)


if __name__ == "__main__":
    main()
