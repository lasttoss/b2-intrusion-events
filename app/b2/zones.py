"""Zone (RoI) state machine: outside -> enter -> dwell -> exit, with duplicate suppression."""
from __future__ import annotations

from dataclasses import dataclass, field

from .geometry import anchor_point, point_in_polygon
from .tracker import Track


@dataclass
class Zone:
    zone_id: str
    camera_id: str
    name: str
    polygon: list[tuple[float, float]]
    min_frames_inside: int = 3      # consecutive frames before "enter" counts
    dwell_seconds: float = 3.0      # stay this long -> one "dwell" event
    cooldown_seconds: float = 8.0   # same class re-entering the same zone inside cooldown is suppressed


@dataclass
class ZoneEvent:
    event_type: str                 # enter | dwell | exit
    zone_id: str
    camera_id: str
    track: Track
    ts: float
    frame_no: int
    evidence: dict = field(default_factory=dict)


class ZoneEngine:
    def __init__(self, zones: list[Zone], occupancy_cap: int = 4096):
        self.zones = zones
        self._last_seen: dict[tuple[str, str, str], float] = {}
        self._occupancy: dict[tuple[str, str], int] = {}
        self.occupancy_cap = occupancy_cap

    def _cooldown_ok(self, camera_id: str, zone_id: str, cls_name: str, now: float) -> bool:
        key = (camera_id, zone_id, cls_name)
        last = self._last_seen.get(key)
        if last is None:
            return True
        zone = next(z for z in self.zones if z.zone_id == zone_id)
        return now - last >= zone.cooldown_seconds

    def evaluate(self, tracks: list[Track], width: int, height: int, now: float,
                 frame_no: int) -> list[ZoneEvent]:
        events: list[ZoneEvent] = []
        for tr in tracks:
            ax, ay = anchor_point(tr.box, width, height)
            hit = next((z for z in self.zones if point_in_polygon(ax, ay, z.polygon)), None)
            if hit is not None and tr.inside_zone not in (None, hit.zone_id):
                # object moved from one zone into another: close the previous zone first
                closing = self._exit(tr, now, frame_no)
                if closing is not None:
                    events.append(closing)
                tr.inside_frames, tr.dwell_sent = 0, False
            if hit is None:
                if tr.inside_zone is not None:
                    closing = self._exit(tr, now, frame_no)
                    if closing is not None:
                        events.append(closing)
                continue
            tr.inside_frames += 1
            if tr.inside_zone is None:
                if tr.inside_frames >= hit.min_frames_inside:
                    if self._cooldown_ok(hit.camera_id, hit.zone_id, tr.cls_name, now):
                        tr.inside_zone, tr.inside_since = hit.zone_id, now
                        tr.enter_emitted = True
                        self._last_seen[(hit.camera_id, hit.zone_id, tr.cls_name)] = now
                        events.append(self._event("enter", hit, tr, now, frame_no, ax, ay))
                    else:
                        # suppressed by cooldown: the object is inside, but no enter was announced,
                        # so a later exit must stay silent too — otherwise the log has exits
                        # without a matching enter and the count stops meaning anything.
                        tr.inside_zone, tr.inside_since = hit.zone_id, now
                        tr.enter_emitted = False
            elif (tr.enter_emitted and not tr.dwell_sent
                  and now - (tr.inside_since or now) >= hit.dwell_seconds):
                tr.dwell_sent = True
                events.append(self._event("dwell", hit, tr, now, frame_no, ax, ay))
        return events

    def _event(self, kind: str, zone: Zone, tr: Track, now: float, frame_no: int,
               ax: float, ay: float) -> ZoneEvent:
        key = (zone.camera_id, zone.zone_id)
        if kind == "enter":
            self._occupancy[key] = min(self._occupancy.get(key, 0) + 1, self.occupancy_cap)
        return ZoneEvent(kind, zone.zone_id, zone.camera_id, tr, now, frame_no,
                         {"anchor": [round(ax, 4), round(ay, 4)],
                          "frames_inside": tr.inside_frames,
                          "hits": tr.hits,
                          "occupancy": self._occupancy.get(key, 0)})

    def _exit(self, tr: Track, now: float, frame_no: int) -> ZoneEvent | None:
        # The zone can be deleted while a track is still inside it (the console removes a RoI, the worker
        # picks the new plan up). The track must still be reset, and there is no zone row left to name.
        # `next()` without a default raised StopIteration here, which killed the poll loop for every camera.
        zone = next((z for z in self.zones if z.zone_id == tr.inside_zone), None)
        emitted = tr.enter_emitted
        tr.inside_zone, tr.inside_frames, tr.dwell_sent, tr.enter_emitted = None, 0, False, False
        if zone is None or not emitted:
            return None
        return ZoneEvent("exit", zone.zone_id, zone.camera_id, tr, now, frame_no,
                         {"frames_inside": 0, "hits": tr.hits})
