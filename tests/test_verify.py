from b2.tracker import Track
from b2.verify import verify
from b2.zones import Zone

Z = Zone("z", "cam", "z", [(0, 0), (1, 0), (1, 1), (0, 1)])


def mk(hits=5, frames=4, conf=0.8, box=(100, 400, 200, 600)):
    tr = Track(1, box, "person", 0, 0, hits=hits, best_conf=conf)
    tr.inside_frames = frames
    return tr


def test_accepts_plausible_object():
    v = verify(mk(), Z, (0.5, 0.5), (720, 1280))
    assert v.accepted and v.score >= 0.7


def test_rejects_flicker():
    v = verify(mk(hits=1, frames=1), Z, (0.5, 0.5), (720, 1280))
    assert not v.accepted
    assert any(r.startswith("rejected") for r in v.reasons)


def test_rejects_tiny_box_at_horizon():
    v = verify(mk(box=(100, 400, 120, 410)), Z, (0.5, 0.5), (720, 1280))
    assert not v.accepted
    assert any("box_height" in r for r in v.reasons)


def test_exit_is_accepted_even_though_counter_reset():
    v = verify(mk(frames=0), Z, (0.5, 0.5), (720, 1280), event_type="exit")
    assert v.accepted
    assert "exit_from_inside_state" in v.reasons


def test_high_score_cannot_rescue_a_failed_gate():
    v = verify(mk(box=(100, 400, 120, 410)), Z, (0.5, 0.5), (720, 1280))
    assert v.score >= 0.7 and not v.accepted


def test_evidence_lists_every_rule():
    v = verify(mk(), Z, (0.5, 0.5), (720, 1280))
    assert len(v.reasons) >= 5
