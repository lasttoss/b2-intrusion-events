"""YOLOv8n via ONNX Runtime. One session per process, static input shape."""
from __future__ import annotations

import os
from dataclasses import dataclass

import cv2
import numpy as np
import onnxruntime as ort

COCO = {0: "person", 1: "bicycle", 2: "car", 3: "motorcycle", 5: "bus", 7: "truck"}
DEFAULT_CLASSES = tuple(COCO)


@dataclass(frozen=True)
class Detection:
    box: tuple[float, float, float, float]   # pixel coords in the source frame
    cls_name: str
    confidence: float


class Detector:
    def __init__(self, model_path: str, imgsz: int = 640, conf: float = 0.35,
                 nms: float = 0.45, classes: tuple[int, ...] = DEFAULT_CLASSES,
                 threads: int | None = None):
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = threads or os.cpu_count() or 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.sess = ort.InferenceSession(model_path, opts, providers=["CPUExecutionProvider"])
        self.input_name = self.sess.get_inputs()[0].name
        self.imgsz, self.conf, self.nms, self.classes = imgsz, conf, nms, set(classes)

    def _letterbox(self, frame: np.ndarray):
        h, w = frame.shape[:2]
        r = min(self.imgsz / h, self.imgsz / w)
        nh, nw = int(round(h * r)), int(round(w * r))
        canvas = np.full((self.imgsz, self.imgsz, 3), 114, np.uint8)
        top, left = (self.imgsz - nh) // 2, (self.imgsz - nw) // 2
        canvas[top:top + nh, left:left + nw] = cv2.resize(frame, (nw, nh))
        blob = canvas[:, :, ::-1].transpose(2, 0, 1)[None].astype(np.float32) / 255.0
        return blob, r, left, top

    def __call__(self, frame: np.ndarray) -> list[Detection]:
        h, w = frame.shape[:2]
        blob, r, left, top = self._letterbox(frame)
        out = self.sess.run(None, {self.input_name: blob})[0][0]   # (84, N)
        scores = out[4:]
        best = scores.argmax(0)
        conf = scores.max(0)
        keep = np.nonzero(conf > self.conf)[0]
        if keep.size == 0:
            return []
        boxes, confs, ids = [], [], []
        for i in keep:
            cx, cy, bw, bh = out[:4, i]
            boxes.append([float((cx - bw / 2 - left) / r), float((cy - bh / 2 - top) / r),
                          float((cx + bw / 2 - left) / r), float((cy + bh / 2 - top) / r)])
            confs.append(float(conf[i]))
            ids.append(int(best[i]))
        kept = cv2.dnn.NMSBoxes(boxes, confs, self.conf, self.nms)
        dets: list[Detection] = []
        for j in np.array(kept).flatten():
            cid = ids[j]
            if cid not in self.classes:
                continue
            x1, y1, x2, y2 = boxes[j]
            dets.append(Detection((max(0.0, x1), max(0.0, y1), min(float(w), x2), min(float(h), y2)),
                                  COCO[cid], confs[j]))
        return dets
