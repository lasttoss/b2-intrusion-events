"""Greedy IoU tracker — enough for zone events, no re-identification needed."""
from __future__ import annotations

from dataclasses import dataclass, field

from .detect import Detection
from .geometry import iou


@dataclass
class Track:
    tid: int
    box: tuple[float, float, float, float]
    cls_name: str
    first_seen: float
    last_seen: float
    hits: int = 1
    best_conf: float = 0.0
    inside_zone: str | None = None
    inside_since: float | None = None
    inside_frames: int = 0
    dwell_sent: bool = False
    enter_emitted: bool = False     # an exit is only meaningful if we announced the enter
    evidence: list[dict] = field(default_factory=list)


class Tracker:
    def __init__(self, iou_threshold: float = 0.3, max_age_s: float = 2.0):
        self.tracks: dict[int, Track] = {}
        self._next = 1
        self.iou_threshold = iou_threshold
        self.max_age_s = max_age_s

    def update(self, dets: list[Detection], now: float) -> list[Track]:
        for tid, tr in list(self.tracks.items()):
            if now - tr.last_seen > self.max_age_s:
                del self.tracks[tid]
        matched: list[Track] = []
        used: set[int] = set()
        for det in dets:
            best, best_iou = None, self.iou_threshold
            for tr in self.tracks.values():
                if tr.cls_name != det.cls_name or tr.tid in used:
                    continue
                score = iou(tr.box, det.box)
                if score > best_iou:
                    best, best_iou = tr, score
            if best is None:
                tr = Track(self._next, det.box, det.cls_name, now, now, best_conf=det.confidence)
                self._next += 1
                self.tracks[tr.tid] = tr
            else:
                tr = best
                tr.box, tr.last_seen = det.box, now
                tr.hits += 1
                tr.best_conf = max(tr.best_conf, det.confidence)
            used.add(tr.tid)
            matched.append(tr)
        return matched
