#!/usr/bin/env bash
# Export YOLOv8n to ONNX at the four sizes used in the report. Static shapes only:
# a static ONNX graph rejects any other input size, and dynamic shapes cost ~15% CPU.
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -m venv .venv 2>/dev/null || true
. .venv/bin/activate 2>/dev/null || true
python3 -m pip install -q --upgrade pip 2>/dev/null || true
python3 -m pip install -q ultralytics onnx onnxruntime 2>/dev/null || true
python3 - <<'PY'
import shutil, pathlib
from ultralytics import YOLO
m = YOLO("yolov8n.pt")
out = pathlib.Path("models"); out.mkdir(exist_ok=True)
for s in (640, 512, 416, 320):
    m.export(format="onnx", imgsz=s, opset=12, dynamic=False)
    shutil.move("yolov8n.onnx", out / f"yolov8n_{s}.onnx")
    print("exported", out / f"yolov8n_{s}.onnx")
PY
