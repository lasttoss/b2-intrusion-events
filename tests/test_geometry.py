from b2.geometry import anchor_point, iou, point_in_polygon

SQUARE = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]
LANE = [(0.0, 0.5), (1.0, 0.5), (1.0, 1.0), (0.0, 1.0)]


def test_point_inside_and_outside():
    assert point_in_polygon(0.5, 0.5, SQUARE)
    assert not point_in_polygon(1.5, 0.5, SQUARE)


def test_lane_band_excludes_upper_half():
    assert point_in_polygon(0.5, 0.75, LANE)
    assert not point_in_polygon(0.5, 0.25, LANE)


def test_concave_polygon_notch():
    notched = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.6, 1.0), (0.6, 0.4), (0.4, 0.4), (0.4, 1.0), (0.0, 1.0)]
    assert point_in_polygon(0.2, 0.5, notched)
    assert not point_in_polygon(0.5, 0.5, notched)


def test_anchor_is_bottom_centre():
    assert anchor_point((100, 100, 300, 400), 1000, 1000) == (0.2, 0.4)


def test_iou_bounds():
    a = (0, 0, 10, 10)
    assert iou(a, a) == 1.0
    assert iou(a, (10, 10, 20, 20)) == 0.0
    assert 0.14 < iou(a, (5, 5, 15, 15)) < 0.15
