from b2.detect import Detection
from b2.tracker import Tracker


def det(box, cls="person", conf=0.8):
    return Detection(box, cls, conf)


def test_same_object_keeps_id():
    t = Tracker()
    a = t.update([det((10, 10, 50, 90))], now=1.0)[0]
    b = t.update([det((14, 12, 54, 92))], now=1.2)[0]
    assert a.tid == b.tid
    assert b.hits == 2


def test_different_class_gets_new_id():
    t = Tracker()
    a = t.update([det((10, 10, 50, 90), "person")], now=1.0)[0]
    b = t.update([det((10, 10, 50, 90), "car")], now=1.1)[0]
    assert a.tid != b.tid


def test_track_expires_after_max_age():
    t = Tracker(max_age_s=1.0)
    t.update([det((10, 10, 50, 90))], now=1.0)
    t.update([], now=2.5)
    assert t.tracks == {}
    new = t.update([det((10, 10, 50, 90))], now=2.6)[0]
    assert new.tid == 2
