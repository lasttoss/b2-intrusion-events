"""Read the container's own cgroup v2 memory state.

Inside Docker on cgroup v2 these files are readable without extra mounts, and they are the only
place where an OOM kill leaves a trace the process itself can find *after* it is restarted.
PSI (`memory.pressure`) is included because it shows stalls before the kill: memory pressure rises
while the process is still alive, so it is the leading indicator, not the post-mortem.
"""
from __future__ import annotations

import os
from pathlib import Path

CGROUP = Path(os.getenv("CGROUP_DIR", "/sys/fs/cgroup"))


def _read(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except Exception:
        return None


def _num(path: Path) -> int | None:
    raw = _read(path)
    if raw is None or raw == "max":
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _stat() -> dict[str, int]:
    """`memory.stat` is the only place that says how much of `memory.current` is reclaimable page cache."""
    out: dict[str, int] = {}
    raw = _read(CGROUP / "memory.stat")
    if raw:
        for line in raw.splitlines():
            key, _, value = line.partition(" ")
            try:
                out[key] = int(value)
            except ValueError:
                pass
    return out


def memory_state() -> dict:
    current = _num(CGROUP / "memory.current") or 0
    peak = _num(CGROUP / "memory.peak")
    limit = _num(CGROUP / "memory.max")
    events: dict[str, int] = {}
    raw_events = _read(CGROUP / "memory.events")
    if raw_events:
        for line in raw_events.splitlines():
            key, _, value = line.partition(" ")
            try:
                events[key] = int(value)
            except ValueError:
                pass
    psi: dict[str, float] = {}
    raw_psi = _read(CGROUP / "memory.pressure")
    if raw_psi:
        for token in raw_psi.replace("\n", " ").split():
            if "=" in token:
                k, _, v = token.partition("=")
                try:
                    psi[k] = float(v)
                except ValueError:
                    pass
    stat = _stat()
    # `memory.current` counts page cache, and with a model file plus clip reads that cache can be most of the
    # limit: on this box it read 96 % of a 1500 MB limit while the process was really using 699 MB. The kernel
    # reclaims inactive_file before it kills anything, so the number that must be compared to the limit is the
    # working set. Reporting `current` turned the memory alert into a permanent false critical.
    inactive_file = stat.get("inactive_file", 0)
    working_set = max(current - inactive_file, 0)
    return {
        # `rss_mb` is kept as the working set on purpose: it is what every caller means by "how much is this
        # process using", and what the limit is measured against.
        "rss_mb": round(working_set / 1024**2, 1),
        "current_mb": round(current / 1024**2, 1),
        "cache_mb": round(inactive_file / 1024**2, 1),
        "anon_mb": round(stat.get("anon", 0) / 1024**2, 1),
        "peak_mb": round(peak / 1024**2, 1) if peak else None,
        "limit_mb": round(limit / 1024**2, 1) if limit else None,
        "used_pct": round(100 * working_set / limit, 1) if limit else None,
        "events": events,
        "oom_kills": events.get("oom_kill", 0),
        "pressure": psi,           # some/full avg10/avg60/avg300 — share of time stalled on memory
    }


def apply_memory_pressure(mb: int) -> list[bytearray]:
    """Drill helper: allocate `mb` megabytes and keep it referenced so the kernel has to act.

    Used by scripts/oom-drill.sh to produce a real OOM kill instead of a simulated one.
    """
    chunks: list[bytearray] = []
    step = 32
    for _ in range(0, mb, step):
        block = bytearray(step * 1024**2)
        block[::4096] = b"\x01" * len(block[::4096])   # touch the pages, otherwise they are not charged
        chunks.append(block)
    return chunks
