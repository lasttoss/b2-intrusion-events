from b2.tracker import Track
from b2.zones import Zone, ZoneEngine

NEAR = Zone("z-near", "cam1", "near", [(0.0, 0.5), (1.0, 0.5), (1.0, 1.0), (0.0, 1.0)],
            min_frames_inside=2, dwell_seconds=2.0, cooldown_seconds=10.0)


def track(now, box=(100, 400, 200, 500)):
    return Track(1, box, "person", now, now, hits=5, best_conf=0.9)


def feed(engine, tr, now, frame):
    return engine.evaluate([tr], 1000, 1000, now, frame)


def test_enter_after_min_frames():
    e = ZoneEngine([NEAR])
    tr = track(1.0)
    assert feed(e, tr, 1.0, 1) == []
    evs = feed(e, tr, 1.2, 2)
    assert [e.event_type for e in evs] == ["enter"]


def test_dwell_once_then_exit():
    e = ZoneEngine([NEAR])
    tr = track(1.0)
    feed(e, tr, 1.0, 1)
    feed(e, tr, 1.1, 2)
    assert feed(e, tr, 3.3, 3)[0].event_type == "dwell"
    assert feed(e, tr, 3.6, 4) == []                      # dwell is emitted once
    tr.box = (100, 100, 200, 200)                          # walked out of the lane
    assert feed(e, tr, 4.0, 5)[0].event_type == "exit"


def test_cooldown_suppresses_immediate_reentry():
    e = ZoneEngine([NEAR])
    tr = track(1.0)
    feed(e, tr, 1.0, 1)
    feed(e, tr, 1.1, 2)
    tr.box = (100, 100, 200, 200)
    feed(e, tr, 1.5, 3)  # exit
    tr.box = (100, 400, 200, 500)
    assert feed(e, tr, 1.6, 4) == []                        # inside cooldown -> counted, not emitted
    assert feed(e, tr, 1.7, 5) == []


def test_no_exit_without_announced_enter():
    """Cooldown-suppressed enter must not produce a lone exit later."""
    zone = Zone("z3", "cam1", "near", NEAR.polygon, 2, 2.0, cooldown_seconds=600.0)
    e = ZoneEngine([zone])
    first = track(1.0)
    first.tid = 1
    feed(e, first, 1.0, 1)
    feed(e, first, 1.1, 2)  # announced enter
    first.box = (100, 100, 200, 200)
    feed(e, first, 1.4, 3)  # announced exit
    second = track(1.5)
    second.tid = 2
    feed(e, second, 1.5, 4)
    feed(e, second, 1.6, 5)  # inside, but cooldown suppresses enter
    second.box = (100, 100, 200, 200)
    assert feed(e, second, 2.0, 6) == []                      # so no exit either


def test_reentry_after_cooldown_emits_enter():
    zone = Zone("z2", "cam1", "near", NEAR.polygon, 2, 2.0, cooldown_seconds=1.0)
    e = ZoneEngine([zone])
    tr = track(1.0)
    feed(e, tr, 1.0, 1)
    feed(e, tr, 1.1, 2)
    tr.box = (100, 100, 200, 200)
    feed(e, tr, 1.5, 3)
    tr.box = (100, 400, 200, 500)
    feed(e, tr, 2.0, 4)
    assert [x.event_type for x in feed(e, tr, 2.7, 5)] == ["enter"]


def test_a_rectangle_is_accepted_and_stored_as_a_polygon():
    """The brief allows a rectangle as well as a polygon; the engine only ever sees a polygon."""
    from b2.api import ZoneIn

    zone = ZoneIn(camera_id="c1", name="half frame", rect=[0.0, 0.5, 1.0, 1.0])
    assert zone.polygon == [[0.0, 0.5], [1.0, 0.5], [1.0, 1.0], [0.0, 1.0]]


def test_a_zone_needs_a_shape():
    import pydantic
    from b2.api import ZoneIn

    for bad in ({}, {"rect": [0.1, 0.1, 0.1, 0.9]}, {"polygon": [[0.1, 0.1], [0.2, 0.2]]}):
        try:
            ZoneIn(camera_id="c1", name="z", **bad)
        except pydantic.ValidationError:
            continue
        raise AssertionError(f"{bad} should have been rejected")
