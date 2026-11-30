"""Pure geometry helpers — no I/O, unit tested."""
from __future__ import annotations

Point = tuple[float, float]
Box = tuple[float, float, float, float]


def point_in_polygon(px: float, py: float, polygon: list[Point]) -> bool:
    """Ray casting. Polygon given in normalized [0,1] coordinates."""
    inside = False
    n = len(polygon)
    for i in range(n):
        x1, y1 = polygon[i]
        x2, y2 = polygon[(i + 1) % n]
        if (y1 > py) != (y2 > py):
            x_cross = (x2 - x1) * (py - y1) / (y2 - y1) + x1
            if px < x_cross:
                inside = not inside
    return inside


def iou(a: Box, b: Box) -> float:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    union = (ax2 - ax1) * (ay2 - ay1) + (bx2 - bx1) * (by2 - by1) - inter
    return inter / union if union > 0 else 0.0


def anchor_point(box: Box, width: int, height: int) -> Point:
    """Anchor = bottom-centre of the box, i.e. where the object touches the ground.

    Using the box centre instead puts a vehicle in the far lane inside the near-lane
    polygon, because perspective compresses the far lane vertically.
    """
    x1, y1, x2, y2 = box
    return ((x1 + x2) / 2 / width, y2 / height)


def normalize_box(box: Box, width: int, height: int) -> Box:
    x1, y1, x2, y2 = box
    return (x1 / width, y1 / height, x2 / width, y2 / height)
