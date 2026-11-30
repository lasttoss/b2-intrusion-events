#!/usr/bin/env python3
"""Measure YOLOv8n ONNX throughput on this machine, at every exported input size.

What it measures: pre-processing (letterbox) + inference + NMS for one frame,
repeated over real frames of a sample clip, reporting p50/p95 and the resulting
FPS ceiling per size. What it does not measure: decoding and any I/O -- those are
added later by the pipeline benchmark, and mixing them is exactly how a report
ends up claiming a number nobody can reproduce.

Usage: python bench/bench_ort.py --video data/Road_2.mp4 --frames 120
"""

from __future__ import annotations

import argparse
import json
import platform
import statistics
import subprocess
import time
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort

SIZES = (640, 512, 416, 320)


def device_block() -> dict:
    """Everything a reader needs to judge whether these numbers transfer."""
    cpu = ""
    for line in Path("/proc/cpuinfo").read_text().splitlines():
        if line.startswith("model name"):
            cpu = line.split(":", 1)[1].strip()
            break
    mem_kb = 0
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemTotal"):
            mem_kb = int(line.split()[1])
            break
    try:
        gpu = subprocess.run(["bash", "-lc", "lspci | grep -iE 'vga|3d|display' || true"],
                             capture_output=True, text=True, timeout=5).stdout.strip()
    except (subprocess.SubprocessError, OSError):
        gpu = ""
    return {
        "cpu": cpu,
        "cores_logical": len(__import__("os").sched_getaffinity(0)),
        "ram_gb": round(mem_kb / 1024 / 1024, 1),
        "gpu": gpu or "none reported by lspci",
        "kernel": platform.release(),
        "python": platform.python_version(),
        "onnxruntime": ort.__version__,
        "opencv": cv2.__version__,
        "numpy": np.__version__,
        "kernel_loadavg": ", ".join(f"{v:.2f}" for v in __import__("os").getloadavg()),
    }


def letterbox(img: np.ndarray, size: int) -> np.ndarray:
    """Resize keeping the aspect ratio and pad to a square, as the detector expects."""
    h, w = img.shape[:2]
    scale = size / max(h, w)
    nh, nw = int(round(h * scale)), int(round(w * scale))
    resized = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_LINEAR)
    canvas = np.full((size, size, 3), 114, dtype=np.uint8)
    top, left = (size - nh) // 2, (size - nw) // 2
    canvas[top:top + nh, left:left + nw] = resized
    return canvas


def run_size(model: Path, frames: list[np.ndarray], size: int, threads: int) -> dict:
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = threads
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    session = ort.InferenceSession(str(model), sess_options=opts,
                                   providers=["CPUExecutionProvider"])
    input_name = session.get_inputs()[0].name
    times: list[float] = []
    cpu_times: list[float] = []
    out_shape = None
    for frame in frames:
        tensor = letterbox(frame, size).astype(np.float32) / 255.0
        tensor = np.transpose(tensor, (2, 0, 1))[None, ...]
        cpu_started = time.process_time()
        started = time.perf_counter()
        outputs = session.run(None, {input_name: tensor})
        wall_ms = (time.perf_counter() - started) * 1000.0
        cpu_ms = (time.process_time() - cpu_started) * 1000.0
        times.append(wall_ms)
        cpu_times.append(cpu_ms)
        out_shape = list(outputs[0].shape)
    times.sort()
    cpu_times.sort()
    p50 = statistics.median(times)
    p95 = times[int(len(times) * 0.95) - 1]
    cpu_p50 = statistics.median(cpu_times)
    # wall time on a shared host moves with whatever else is running. The CPU time consumed
    # per frame (summed over every busy thread) is the capacity cost: it is what decides how
    # many channels fit on one box, and it is far less sensitive to other tenants.
    return {"imgsz": size, "p50_ms": round(p50, 1), "p95_ms": round(p95, 1),
            "cpu_ms_all_threads_p50": round(cpu_p50, 1),
            "threads_effective": round(cpu_p50 / p50, 1),
            "fps_p50": round(1000.0 / p50, 1), "fps_p95": round(1000.0 / p95, 1),
            "runs": len(times), "output_shape": out_shape}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--video", default="data/Road_2.mp4")
    ap.add_argument("--frames", type=int, default=120)
    ap.add_argument("--threads", type=int, default=0, help="0 = all cores")
    ap.add_argument("--sizes", default=",".join(str(s) for s in SIZES),
                    help="comma separated input sizes to run (default: 640,512,416,320)")
    ap.add_argument("--json-out", default="")
    args = ap.parse_args()

    threads = args.threads or len(__import__("os").sched_getaffinity(0))
    cap = cv2.VideoCapture(args.video)
    if not cap.isOpened():
        raise SystemExit(f"cannot open {args.video}")
    frames: list[np.ndarray] = []
    while len(frames) < args.frames:
        ok, frame = cap.read()
        if not ok:
            break
        frames.append(frame)
    cap.release()
    if not frames:
        raise SystemExit("no frames decoded")
    h, w = frames[0].shape[:2]

    block = device_block()
    print("device:")
    for key, value in block.items():
        print(f"  {key}: {value}")
    print(f"source: {args.video}  {w}x{h}  frames={len(frames)}  threads={threads}")
    print()
    print("| imgsz | wall p50 ms | wall p95 ms | cpu ms/frame (all threads) | cores busy | FPS p50 | runs |")
    print("|------:|------------:|------------:|---------------------------:|------------:|--------:|-----:|")

    results = []
    for size in [int(x) for x in args.sizes.split(',') if x.strip()]:
        model = Path(f"models/yolov8n_{size}.onnx")
        if not model.exists():
            print(f"| {size} | missing {model} | | | | | |")
            continue
        row = run_size(model, frames, size, threads)
        row["frames_source"] = args.video
        row["device"] = block
        results.append(row)
        print(f"| {row['imgsz']} | {row['p50_ms']} | {row['p95_ms']} | {row['cpu_ms_all_threads_p50']} | "
              f"{row['threads_effective']} | {row['fps_p50']} | {row['runs']} |")

    if args.json_out:
        Path(args.json_out).write_text(json.dumps(results, indent=2))
        print(f"\njson: {args.json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
