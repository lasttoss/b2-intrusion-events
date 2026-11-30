# Measurements — this machine, this repo, these logs

Every number here comes from a run on the host described below. The raw output of each run is committed in
`docs/logs/`, and the run itself prints the device block, the source clip and the host load, so a reader can
judge whether the number transfers.

## Device

| item | value |
|---|---|
| CPU | AMD Ryzen 7 8845HS w/ Radeon 780M Graphics — 8 cores / 16 threads (Zen 4) |
| RAM | 22.8 GB |
| GPU | none discrete: AMD Phoenix3 iGPU, no CUDA, no officially supported ROCm target ⇒ **CPU inference only** |
| kernel | 7.0.0-44-generic |
| python / onnxruntime / opencv / numpy | 3.12.3 / 1.32.0 / 5.1.0 / 2.3.4 |
| source clip | `data/Road_2.mp4`, 1280×720, 300 frames sampled |
| host state during the canonical run | no other container running (only the memory service), load average falling from a previous stack; `vmstat` idle reported in every log |

## Stage 1 — detector throughput (`bench/bench_ort.py`, `docs/logs/bench-ort-*-canonical.log`)

YOLOv8n ONNX, static shape per export, letterbox pre-processing included, NMS excluded, 300 frames per size,
`intra_op_num_threads = 16`, host otherwise empty (`docs/logs/bench-ort-*-idlehost.log`).

| imgsz | wall p50 ms | wall p95 ms | CPU ms per frame (all threads) | cores busy | FPS p50 |
|------:|------------:|------------:|-------------------------------:|-----------:|--------:|
| 640 | 24.2 | 38.7 | 373.0 | 15.4 | **41.4** |
| 512 | 18.4 | 30.9 | 279.1 | 15.1 | **54.2** |
| 416 | 15.1 | 31.3 | 225.3 | 14.9 | **66.3** |
| 320 | 8.5 | 15.8 | 130.8 | 15.3 | **117.0** |

### How to read this table

- **Wall time** is what a single channel feels, and it moves with whatever else runs on the host. On an empty
  host three repetitions of the 640 case gave **40.8 / 44.0 / 43.3 FPS** (±3.5 %,
  `docs/logs/bench-ort-stability-*.log`). Earlier runs taken while another video stack was using 13 of 16
  cores gave 15–23 FPS for the same work — that run is kept in `docs/logs/` as the counter-example, because
  a throughput number without its host conditions is folklore.
- **CPU ms per frame** is the capacity cost, and it is the number that decides how many channels fit:
  one 640 detection costs **≈ 0.37 CPU-seconds** spread over ~15 threads. That is the honest way to read a
  16-thread machine: one frame in flight already uses most of it, and the wall time looks good only because
  the work parallelises well.
- **The capacity arithmetic that follows** (used in the report and in `docs/architecture.md`):
  4 channels × 5 analysed FPS = 20 frames/s × 0.37 CPU-s ≈ **7.5 of 16 logical cores** at 640 — the target
  the defaults in `.env.example` are set to (`TARGET_FPS=5`, `EVERY_N=3`). Doubling to 8 FPS per channel needs
  ~12 cores, which is why 512 (0.28 CPU-s) is the recommended size past four channels.
- The CPU cost column shows the difference that wall time hides: 640 → 512 saves 25 % CPU and halves the
  worst case (p95 38.7 → 30.9 ms), which is what matters when several channels share one box.

## Stage 2 — pipeline (RTSP → events) — *pending*

The end-to-end table (decode + inference + tracking + zone logic + snapshot, with and without event I/O)
is produced by the containerised run in stage 3 of the plan and lands in this file with its log. It is not
written here in advance: an end-to-end FPS that was not measured is exactly the kind of number this
submission refuses to publish.

## Reproducing

```bash
make venv                      # pinned dependencies in .venv
make models                    # export the four ONNX sizes (needs torch) — or use the committed model
python bench/bench_ort.py --video data/Road_2.mp4 --frames 200
```

Run it on an idle host, or read the `loadavg` line the script prints, because the wall column depends on it.
