"""Retention and backup: the code that keeps a single-box install alive for a year.

Every case here is a leak someone would only find on the box six months later: an orphan snapshot nobody
references, an old clip a surviving row still points at, a backup directory that grows without a bound.
"""
from __future__ import annotations

import importlib
import os
import pathlib
import sqlite3
import sys
import time
from types import SimpleNamespace

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
DAY = 86400.0


@pytest.fixture(scope="module")
def maint(tmp_path_factory, fresh_modules):
    tmp = tmp_path_factory.mktemp("maintenance")
    for sub in ("snap", "clips", "backups"):
        (tmp / sub).mkdir()
    os.environ.update({"DB_PATH": str(tmp / "b2.db"), "OUT_DIR": str(tmp)})
    fresh_modules()
    mod = importlib.import_module("b2.maintenance")
    store_cls = importlib.import_module("b2.db").Store
    store = store_cls(str(tmp / "b2.db"))
    store.init()
    return SimpleNamespace(mod=mod, tmp=tmp, store=store, db=str(tmp / "b2.db"))


def _event(ts: float, **over) -> dict:
    ev = {"ts": ts, "camera_id": "cam-1", "zone_id": "z1", "event_type": "enter",
          "object_class": "person", "confidence": 0.9, "frame_no": 1, "track_id": 1,
          "decision": "enter", "evidence": {"reasons": []}}
    ev.update(over)
    return ev


def _touch(path: pathlib.Path, when: float, payload: bytes = b"x") -> pathlib.Path:
    path.write_bytes(payload)
    os.utime(path, (when, when))
    return path


def _old_activity(db: str, ts: float) -> None:
    with sqlite3.connect(db) as con:
        con.execute("INSERT INTO activity (ts, level, component, code, message) "
                    "VALUES (?,?,?,?,?)", (ts, "warn", "worker", "OLD_ROW", "ancient"))


def test_prune_keeps_referenced_files_and_removes_orphans_and_old_rows(maint):
    m, now = maint.mod, time.time()
    # rows: one past the 90-day event horizon, one inside it
    maint.store.add_event(_event(now - 200 * DAY, snapshot="snap/old.jpg"))
    maint.store.add_event(_event(now - 10 * DAY, snapshot="snap/keep.jpg", clip="clips/keep.mp4"))
    _old_activity(maint.db, now - 8 * DAY)
    _old_activity(maint.db, now - 1 * DAY)

    _touch(maint.tmp / "snap" / "keep.jpg", now - DAY)                    # referenced, recent -> kept
    _touch(maint.tmp / "snap" / "orphan.jpg", now - DAY)                  # nobody points at it -> removed
    _touch(maint.tmp / "snap" / "old.jpg", now - 200 * DAY)               # referenced but past 30 days -> removed
    _touch(maint.tmp / "clips" / "keep.mp4", now - DAY)
    _touch(maint.tmp / "clips" / "orphan.mp4", now - DAY)
    _touch(maint.tmp / "clips" / "old.mp4", now - 200 * DAY)
    _touch(maint.tmp / "snap" / "unrelated.txt", now - 300 * DAY)         # not a snapshot: never touched

    removed = m.prune(maint.db)
    assert removed == {"activity": 1, "events": 1, "snapshots": 2, "clips": 2}

    snap = maint.tmp / "snap"
    assert (snap / "keep.jpg").is_file()
    assert not (snap / "orphan.jpg").exists()
    assert not (snap / "old.jpg").exists()
    assert (snap / "unrelated.txt").is_file()

    clips = maint.tmp / "clips"
    assert (clips / "keep.mp4").is_file()
    assert not (clips / "orphan.mp4").exists()
    assert not (clips / "old.mp4").exists()

    surviving = maint.store.list_events(limit=10)
    assert [e["ts"] for e in surviving] == [now - 10 * DAY]
    assert [a["message"] for a in maint.store.list_activity(code="OLD_ROW")] == ["ancient"]


def test_prune_is_safe_when_the_output_directories_do_not_exist(maint, tmp_path, monkeypatch):
    m = maint.mod
    monkeypatch.setattr(m, "SNAP", tmp_path / "no-snap")
    monkeypatch.setattr(m, "CLIPS", tmp_path / "no-clips")
    removed = m.prune(maint.db)
    assert removed["snapshots"] == 0 and removed["clips"] == 0


def test_backup_writes_a_readable_copy_and_rotates_to_backup_keep(maint, tmp_path, monkeypatch):
    m = maint.mod
    backups = tmp_path / "backups"
    backups.mkdir()
    monkeypatch.setattr(m, "BACKUPS", backups)
    monkeypatch.setattr(m, "BACKUP_KEEP", 3)
    for i in range(4):                                       # four older runs already on disk
        _touch(backups / f"b2-2020010{i + 1}-000000.db", time.time(), b"old")

    dest = m.backup(maint.db)
    assert dest is not None and dest.is_file()
    kept = sorted(backups.glob("b2-*.db"))
    assert len(kept) == 3, "the directory must not grow past BACKUP_KEEP"
    assert dest in kept and max(kept) == dest
    with sqlite3.connect(dest) as con:                        # the copy is a working database
        assert con.execute("SELECT COUNT(*) FROM events").fetchone()[0] >= 1


def test_backup_returns_none_for_a_missing_database(maint, tmp_path, monkeypatch):
    m = maint.mod
    monkeypatch.setattr(m, "BACKUPS", tmp_path / "backups")
    assert m.backup(str(tmp_path / "absent.db")) is None


def test_report_counts_what_is_on_disk(maint):
    m = maint.mod
    report = m.report()
    assert report["events"] >= 1 and report["activity"] >= 1
    assert report["snapshots"] >= 1                             # keep.jpg survived the prune
    assert set(report) == {"events", "activity", "snapshots", "out_mb", "backups"}


def test_main_runs_one_pass_and_returns(maint, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["b2.maintenance", "--no-backup"])
    maint.mod.main()                                            # --loop is what makes it a service
    out = capsys.readouterr().out
    assert "pruned=" in out and "backup=None" in out


def test_no_arguments_is_a_single_pass_so_a_cronjob_needs_no_flag(maint, monkeypatch, capsys):
    """The CronJob and the two runbook pages used to pass `--once`, which the parser never accepted, so the
    retention job failed at every schedule tick and the "run retention by hand" command failed mid-incident.
    Running with no flags has to be the one-pass form."""
    monkeypatch.setattr(sys, "argv", ["b2.maintenance"])
    maint.mod.main()
    assert "pruned=" in capsys.readouterr().out


def test_the_parser_rejects_the_flag_that_never_existed(maint, monkeypatch):
    """Guards the other direction: if `--once` is ever added, this test fails and the four places that
    documented the no-flag form get revisited instead of silently drifting."""
    monkeypatch.setattr(sys, "argv", ["b2.maintenance", "--once"])
    with pytest.raises(SystemExit):
        maint.mod.main()
