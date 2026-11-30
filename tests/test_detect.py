"""YOLOv8 post-processing: letterbox, confidence gate, class filter and NMS.

The ONNX session is the only thing faked (`ort.InferenceSession`); the arithmetic that turns (84, N) model
output into pixel-space boxes is the code under test, and it is the part that silently produces boxes in the
letterbox frame instead of the camera frame.
"""
from __future__ import annotations

import importlib
from types import SimpleNamespace

import numpy as np
import pytest


@pytest.fixture(scope="module")
def detect(fresh_modules):
    fresh_modules()
    return importlib.import_module("b2.detect")


class FakeSession:
    output = np.zeros((1, 84, 1), np.float32)
    last_feed: dict = {}

    def __init__(self, path, opts, providers):
        self.path = path
        self.opts = opts

    def get_inputs(self):
        return [SimpleNamespace(name="images")]

    def run(self, _outputs, feed):
        FakeSession.last_feed = feed
        return [FakeSession.output]


@pytest.fixture
def detector(detect, monkeypatch):
    monkeypatch.setattr(detect.ort, "InferenceSession", FakeSession)
    return detect.Detector("/models/fake.onnx")


def _output(rows: list[tuple[int, float, float, float, float, float]], n: int = 1) -> np.ndarray:
    """rows are (class_id, cx, cy, w, h, score); everything else scores 0.01."""
    out = np.full((1, 84, n), 0.01, np.float32)
    out[0, 4:, :] = 0.01
    for i, (cid, cx, cy, bw, bh, score) in enumerate(rows):
        out[0, 0, i], out[0, 1, i], out[0, 2, i], out[0, 3, i] = cx, cy, bw, bh
        out[0, 4:, i] = 0.01
        out[0, 4 + cid, i] = score
    return out


def test_letterbox_pads_to_a_square_and_scales_the_frame(detect, detector):
    frame = np.zeros((480, 640, 3), np.uint8)
    blob, ratio, left, top = detector._letterbox(frame)
    assert blob.shape == (1, 3, 640, 640)
    assert blob.dtype == np.float32 and 0.0 <= blob.min() and blob.max() <= 1.0
    assert (ratio, left, top) == (1.0, 0, 80)               # 640x480 in a 640 square: 80 px of grey at the top


def test_a_detection_is_mapped_back_to_frame_pixels(detector):
    FakeSession.output = _output([(0, 320, 240, 100, 200, 0.90)])
    frame = np.zeros((480, 640, 3), np.uint8)
    dets = detector(frame)
    assert len(dets) == 1
    det = dets[0]
    assert det.cls_name == "person"
    assert det.confidence == pytest.approx(0.90, abs=1e-6)
    x1, y1, x2, y2 = det.box
    assert (round(x1), round(y1), round(x2), round(y2)) == (270, 60, 370, 260)


def test_a_box_hanging_off_the_frame_is_clipped_not_negative(detector):
    FakeSession.output = _output([(0, 5, 10, 100, 100, 0.90)])
    det = detector(np.zeros((480, 640, 3), np.uint8))[0]
    assert det.box[0] == 0.0 and det.box[1] == 0.0
    assert det.box[2] <= 640.0 and det.box[3] <= 480.0


def test_the_confidence_gate_drops_weak_boxes(detector):
    FakeSession.output = _output([(0, 320, 240, 100, 200, 0.20)])   # conf default is 0.35
    assert detector(np.zeros((480, 640, 3), np.uint8)) == []


def test_a_class_the_service_does_not_report_is_dropped(detector):
    FakeSession.output = _output([(4, 320, 240, 100, 200, 0.95)])   # COCO class 4 = airplane, not in DEFAULT_CLASSES
    assert detector(np.zeros((480, 640, 3), np.uint8)) == []


def test_nms_collapses_two_boxes_on_the_same_object(detector):
    FakeSession.output = _output([
        (0, 320, 240, 100, 200, 0.90),
        (0, 322, 242, 100, 200, 0.60),                      # same object, lower score
        (2, 100, 240, 80, 80, 0.80),                        # a car elsewhere: kept
    ], n=3)
    dets = detector(np.zeros((480, 640, 3), np.uint8))
    assert sorted(d.cls_name for d in dets) == ["car", "person"]
    person = [d for d in dets if d.cls_name == "person"][0]
    assert person.confidence == pytest.approx(0.90)


def test_no_candidate_over_threshold_returns_an_empty_list(detector):
    FakeSession.output = _output([])
    assert detector(np.zeros((480, 640, 3), np.uint8)) == []


def test_the_model_sees_the_letterboxed_blob(detector):
    FakeSession.output = _output([])
    detector(np.zeros((480, 640, 3), np.uint8))
    blob = FakeSession.last_feed["images"]
    assert blob.shape == (1, 3, 640, 640) and blob.dtype == np.float32
