"""Disk pressure: the alert that three documents promised and no code ever measured.

The measurement belongs to `maintenance` (it owns retention and the pass that can clear the condition); the
API surfaces the row so `/api/alerts` and the console banner carry it. A single box with no Prometheus still
alerts, which is the whole point of doing it in-app.
"""
from __future__ import annotations

import importlib
import json
import os
import pathlib
from types import SimpleNamespace

import pytest


@pytest.fixture(scope="module")
def maint(tmp_path_factory, fresh_modules):
    tmp = tmp_path_factory.mktemp("disk")
    for sub in ("snap", "clips", "backups"):
        (tmp / sub).mkdir()
    os.environ.update({"DB_PATH": str(tmp / "b2.db"), "OUT_DIR": str(tmp)})
    fresh_modules()
    mod = importlib.import_module("b2.maintenance")
    store = importlib.import_module("b2.db").Store(str(tmp / "b2.db"))
    store.init()
    return SimpleNamespace(mod=mod, tmp=tmp, store=store)


@pytest.fixture(autouse=True)
def _reset_disk_memory(maint):
    """The renotify window is process state; a leftover from the previous test would hide the next alert."""
    maint.mod._LAST_DISK_ALERT.clear()
    maint.mod._LAST_DISK_LEVEL = "ok"
    yield
    maint.mod._LAST_DISK_ALERT.clear()
    maint.mod._LAST_DISK_LEVEL = "ok"


def _state(level: str, pct: float) -> dict:
    return {"path": "/out", "used_pct": pct, "free_mb": 10.0, "total_mb": 100.0, "level": level}


def test_disk_state_reads_the_filesystem_behind_out(maint, monkeypatch):
    """The number comes from the volume, not from the size of the files inside it."""
    usage = SimpleNamespace(total=100 * 1024**2, used=90 * 1024**2, free=10 * 1024**2)
    monkeypatch.setattr(maint.mod, "shutil", SimpleNamespace(disk_usage=lambda p: usage))

    st = maint.mod.disk_state()

    assert st["used_pct"] == 90.0
    assert st["free_mb"] == 10.0
    assert st["level"] == "warn", "90 % is over the 85 % warning threshold"
    assert pathlib.Path(st["path"]) == maint.tmp


def test_a_healthy_volume_writes_nothing(maint):
    assert maint.mod.disk_state.__module__ == "b2.maintenance"
    assert maint.mod.check_disk(state=_state("ok", 40.0)) is None
    assert maint.store.list_activity(component="maintenance") == [], "no row for a volume that is fine"


def test_warn_and_crit_write_the_measurement_they_fired_on(maint):
    warn = maint.mod.check_disk(state=_state("warn", 88.4), now=1000.0)
    assert warn == {
        "code": "ALERT_DISK_WARN", "severity": "warning", "camera_id": None,
        "message": warn["message"], "context": warn["context"],
    }
    row = maint.store.list_activity(component="maintenance", code="ALERT_DISK_WARN")[0]
    assert row["level"] == "warn"
    ctx = json.loads(row["context"])
    assert ctx["used_pct"] == 88.4 and ctx["warn_pct"] == 85.0 and ctx["crit_pct"] == 95.0
    assert "88.4% used" in row["message"] and "/out" in row["message"]

    # a level change is news even a second later: warn -> crit must not wait out the quiet window
    crit = maint.mod.check_disk(state=_state("crit", 96.2), now=1001.0)
    assert crit["code"] == "ALERT_DISK_CRIT" and crit["severity"] == "critical"
    crit_row = maint.store.list_activity(component="maintenance", code="ALERT_DISK_CRIT")[0]
    assert crit_row["level"] == "error"
    assert json.loads(crit_row["context"])["used_pct"] == 96.2


def test_the_same_breach_is_written_once_per_renotify_window(maint):
    before = len(maint.store.list_activity(component="maintenance", code="ALERT_DISK_WARN"))
    first = maint.mod.check_disk(state=_state("warn", 90.0), now=10_000.0)
    quiet = maint.mod.check_disk(state=_state("warn", 90.0), now=10_006.0)   # the loop's next pass
    assert first and first["code"] == "ALERT_DISK_WARN"
    assert quiet is None, "6 s later must not write the same sentence again"
    assert len(maint.store.list_activity(component="maintenance", code="ALERT_DISK_WARN")) == before + 1

    later = maint.mod.check_disk(state=_state("warn", 91.0),
                                 now=10_000.0 + maint.mod.DISK_RENOTIFY_S + 1)
    assert later["code"] == "ALERT_DISK_WARN"
    assert len(maint.store.list_activity(component="maintenance", code="ALERT_DISK_WARN")) == before + 2


def test_recovery_writes_a_row_so_the_api_can_stop_reporting_the_alert(maint):
    before = len(maint.store.list_activity(component="maintenance", code="DISK_RECOVERED"))
    maint.mod.check_disk(state=_state("warn", 90.0), now=20_000.0)
    assert maint.mod.check_disk(state=_state("ok", 40.0), now=20_010.0) is None

    rows = maint.store.list_activity(component="maintenance", code="DISK_RECOVERED")
    assert len(rows) == before + 1
    assert rows[0]["level"] == "info" and "back to 40.0%" in rows[0]["message"]


def test_api_alerts_surface_the_newest_disk_row_and_clear_on_recovery(api):
    store = api.mod.store
    store.add_activity("warn", "maintenance", "ALERT_DISK_WARN",
                       "/out is 88.0% used (120.0 MB free) — over the warn threshold 85.0%",
                       None, {"used_pct": 88.0, "free_mb": 120.0})
    active = api.client.get("/api/alerts").json()["active"]
    disk = [a for a in active if a["code"] == "ALERT_DISK_WARN"]
    assert disk, "the row maintenance wrote must appear in /api/alerts"
    assert disk[0]["severity"] == "warning" and disk[0]["camera_id"] is None
    assert disk[0]["context"]["used_pct"] == 88.0

    store.add_activity("info", "maintenance", "DISK_RECOVERED",
                       "disk usage back to 40.0% (below 85.0%)", None, {"used_pct": 40.0})
    active = api.client.get("/api/alerts").json()["active"]
    assert not [a for a in active if a["code"] == "ALERT_DISK_WARN"], "recovery must clear the alert"
