"""Draw the decision onto the frame, and keep a short clip around every event.

A JPEG proves what one frame looked like. A five-second clip proves what happened: the object
comes in, the zone lights up, the exit fires. That is the difference between a report and evidence.
"""
from __future__ import annotations

from collections import deque

import cv2
import numpy as np

FONT = cv2.FONT_HERSHEY_SIMPLEX


def draw(frame: np.ndarray, zone_polygons: list[list[tuple[float, float]]],
         boxes: list[tuple[tuple[float, float, float, float], str, float]],
         banner: str | None = None) -> np.ndarray:
    out = frame.copy()
    h, w = out.shape[:2]
    for poly in zone_polygons:
        pts = np.array([[int(x * w), int(y * h)] for x, y in poly], np.int32)
        cv2.polylines(out, [pts], True, (54, 108, 235), 2)
    for (x1, y1, x2, y2), label, conf in boxes:
        cv2.rectangle(out, (int(x1), int(y1)), (int(x2), int(y2)), (54, 197, 63), 2)
        text = f"{label} {conf:.2f}"
        (tw, th), _ = cv2.getTextSize(text, FONT, 0.45, 1)
        cv2.rectangle(out, (int(x1), int(y1) - th - 4), (int(x1) + tw + 4, int(y1)), (54, 197, 63), -1)
        cv2.putText(out, text, (int(x1) + 2, int(y1) - 3), FONT, 0.45, (10, 10, 10), 1, cv2.LINE_AA)
    if banner:
        cv2.rectangle(out, (0, 0), (w, 25), (24, 24, 24), -1)
        cv2.putText(out, banner, (8, 18), FONT, 0.5, (235, 108, 54), 1, cv2.LINE_AA)
    return out


class ClipBuffer:
    """Rolling buffer of annotated frames per camera; on an event, write those frames to an mp4."""

    def __init__(self, seconds: float = 5.0, fps: float = 5.0):
        self.maxlen = max(2, int(seconds * fps))
        self.fps = fps
        self.frames: dict[str, deque] = {}

    def push(self, camera_id: str, frame: np.ndarray) -> None:
        buf = self.frames.setdefault(camera_id, deque(maxlen=self.maxlen))
        buf.append(frame.copy())

    def write(self, camera_id: str, path: str) -> str | None:
        buf = self.frames.get(camera_id)
        if not buf:
            return None
        h, w = buf[0].shape[:2]
        writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), self.fps, (w, h))
        if not writer.isOpened():
            return None
        for frame in buf:
            writer.write(frame)
        writer.release()
        return path
