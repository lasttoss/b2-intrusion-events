"""Drawing/encoding helpers and the cgroup reader.

`annotate` is what makes the evidence explain itself (zones and boxes drawn on the frame), `meminfo` is the
only place an OOM kill leaves a trace the process can find after it restarted. Neither needs a camera or a
container: one works on a numpy array, the other on four small files.
"""
from __future__ import annotations

import importlib

import numpy as np
import pytest


@pytest.fixture(scope="module")
def annotate(fresh_modules):
    fresh_modules()
    return importlib.import_module("b2.annotate")


@pytest.fixture(scope="module")
def meminfo(fresh_modules):
    fresh_modules()
    return importlib.import_module("b2.meminfo")


FRAME = np.full((120, 160, 3), 7, np.uint8)


# --------------------------------------------------------------------- draw
def test_draw_returns_a_new_image_with_the_boxes_and_banner(annotate):
    zone = [[(0.0, 0.5), (1.0, 0.5), (1.0, 1.0), (0.0, 1.0)]]
    boxes = [((10.0, 20.0, 60.0, 100.0), "person", 0.91)]
    out = annotate.draw(FRAME, zone, boxes, banner="Gate 1 12:00:00")
    assert out.shape == FRAME.shape and out is not FRAME
    assert np.array_equal(FRAME, np.full((120, 160, 3), 7, np.uint8)), "the source frame must not be mutated"
    assert not np.array_equal(out, FRAME)
    assert tuple(out[2, 80]) != (7, 7, 7)                   # the banner bar was painted
    plain = annotate.draw(FRAME, [], [])
    assert np.array_equal(plain, FRAME)                     # nothing to draw: an exact copy


def test_clip_buffer_keeps_only_the_window(annotate):
    buf = annotate.ClipBuffer(seconds=1.0, fps=2.0)          # maxlen = 2
    frames = [np.full((8, 8, 3), i, np.uint8) for i in range(3)]
    for frame in frames:
        buf.push("cam-1", frame)
    assert len(buf.frames["cam-1"]) == 2
    assert int(buf.frames["cam-1"][-1][0, 0, 0]) == 2        # newest kept
    frames[0][:] = 99                                        # the buffer holds copies, not references
    assert int(buf.frames["cam-1"][0][0, 0, 0]) == 1


def test_clip_buffer_writes_every_frame_of_the_window(annotate, tmp_path, monkeypatch):
    written: list = []

    class Writer:
        def __init__(self, path, fourcc, fps, size):
            written.append(("path", path, fps, size))

        def isOpened(self):
            return True

        def write(self, frame):
            written.append(("frame", int(frame[0, 0, 0])))

        def release(self):
            written.append(("released",))

    monkeypatch.setattr(annotate.cv2, "VideoWriter", Writer)
    buf = annotate.ClipBuffer(seconds=1.0, fps=2.0)
    for i in range(2):
        buf.push("cam-1", np.full((8, 8, 3), i, np.uint8))
    dest = tmp_path / "clip.mp4"
    assert buf.write("cam-1", str(dest)) == str(dest)
    assert ("path", str(dest), 2.0, (8, 8)) in written
    assert ("frame", 0) in written and ("frame", 1) in written
    assert ("released",) in written
    assert buf.write("no-such-camera", str(dest)) is None


def test_clip_buffer_gives_up_when_the_encoder_cannot_open_the_file(annotate, tmp_path, monkeypatch):
    class Closed:
        def __init__(self, *a, **k):
            pass

        def isOpened(self):
            return False

    monkeypatch.setattr(annotate.cv2, "VideoWriter", Closed)
    buf = annotate.ClipBuffer()
    buf.push("cam-1", FRAME)
    assert buf.write("cam-1", str(tmp_path / "x.mp4")) is None


# ------------------------------------------------------------------- meminfo
def test_memory_state_reads_the_cgroup_files(meminfo, tmp_path, monkeypatch):
    (tmp_path / "memory.current").write_text(f"{100 * 1024**2}\n")
    (tmp_path / "memory.peak").write_text(f"{200 * 1024**2}\n")
    (tmp_path / "memory.max").write_text(f"{1024 * 1024**2}\n")
    (tmp_path / "memory.events").write_text("low 0\nhigh 3\nmax 5\noom 1\noom_kill 2\n")
    (tmp_path / "memory.pressure").write_text("some avg10=1.50 avg60=0.50 avg300=0.10 total=10\n")
    (tmp_path / "memory.stat").write_text(f"anon {80 * 1024**2}\nfile {20 * 1024**2}\n"
                                          f"inactive_file {20 * 1024**2}\n")
    monkeypatch.setattr(meminfo, "CGROUP", tmp_path)

    state = meminfo.memory_state()
    # working set = current - reclaimable cache, which is what the limit is compared against
    assert state["rss_mb"] == 80.0
    assert state["current_mb"] == 100.0
    assert state["cache_mb"] == 20.0
    assert state["anon_mb"] == 80.0
    assert state["peak_mb"] == 200.0
    assert state["limit_mb"] == 1024.0
    assert state["used_pct"] == 7.8
    assert state["events"] == {"low": 0, "high": 3, "max": 5, "oom": 1, "oom_kill": 2}
    assert state["oom_kills"] == 2
    assert state["pressure"]["avg10"] == 1.5 and state["pressure"]["total"] == 10.0


def test_memory_state_without_cgroup_files_is_honest_about_unknown_values(meminfo, tmp_path, monkeypatch):
    monkeypatch.setattr(meminfo, "CGROUP", tmp_path)
    state = meminfo.memory_state()
    assert state == {"rss_mb": 0.0, "current_mb": 0.0, "cache_mb": 0.0, "anon_mb": 0.0,
                     "peak_mb": None, "limit_mb": None, "used_pct": None,
                     "events": {}, "oom_kills": 0, "pressure": {}}


def test_memory_max_can_literally_be_max_and_garbage_is_skipped(meminfo, tmp_path, monkeypatch):
    (tmp_path / "memory.current").write_text("not-a-number")
    (tmp_path / "memory.max").write_text("max")
    (tmp_path / "memory.peak").write_text("")
    (tmp_path / "memory.events").write_text("garbage-line\noom_kill x\n")
    (tmp_path / "memory.pressure").write_text("some avg10=nan-ish total=1\n")
    monkeypatch.setattr(meminfo, "CGROUP", tmp_path)
    state = meminfo.memory_state()
    assert state["rss_mb"] == 0.0 and state["limit_mb"] is None and state["used_pct"] is None
    assert state["peak_mb"] is None and state["events"] == {}
    assert state["pressure"] == {"total": 1.0}


def test_apply_memory_pressure_touches_the_pages_it_allocates(meminfo):
    chunks = meminfo.apply_memory_pressure(32)
    assert len(chunks) == 1 and len(chunks[0]) == 32 * 1024**2
    assert chunks[0][0] == 1                                 # the pages were written, so the kernel charges them


def test_reclaimable_page_cache_does_not_count_towards_the_limit(meminfo, tmp_path, monkeypatch):
    """The regression this was written for: on this box `memory.current` read 96 % of a 1500 MB limit while the
    process used 700 MB, because the model file and clip reads sit in page cache. Compared against the limit, that
    is a permanent false critical — the alert that is supposed to precede an OOM kill fired forever on a healthy
    worker. Until the kernel needs the pages they are not usage, so the working set is the number that counts."""
    (tmp_path / "memory.current").write_text(f"{1516 * 1024**2}\n")      # total, cache included
    (tmp_path / "memory.max").write_text(f"{1573 * 1024**2}\n")
    (tmp_path / "memory.stat").write_text(f"anon {700 * 1024**2}\nfile {765 * 1024**2}\n"
                                          f"inactive_file {749 * 1024**2}\nactive_file {16 * 1024**2}\n")
    monkeypatch.setattr(meminfo, "CGROUP", tmp_path)

    state = meminfo.memory_state()
    assert state["current_mb"] == 1516.0
    assert state["rss_mb"] == 767.0                       # 1516 - 749 reclaimable
    assert state["used_pct"] < 50.0                        # was 96.4 % before the fix
