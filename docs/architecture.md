# Architecture

Read this before changing anything. Every decision below records the alternative that was rejected and the
failure that made the choice, because a decision without its alternative is just a preference.

## 1. What the system is

One host runs a camera-analytics stack: RTSP streams in, intrusion events out, a browser console on top.
Nothing in it needs a second machine, and the numbers in `docs/measurements.md` are what decide when that
stops being true.

![Container architecture: worker, api, SQLite, maintenance and notifier inside one compose network; the api
is the only writer of the database and of ./out.](figures/architecture.png)

**Figure 1** — The five roles and who may talk to whom. Detail on each boundary is in §2 and §5.

## 2. Five roles, and what each one is not allowed to do

| role | owns | is not allowed to |
|---|---|---|
| **api** | the SQLite file, the event store, the OpenAPI document, the WebSocket fan-out, the console files | decode video, run inference, write snapshots by itself |
| **worker** | decoding, inference, tracking, zone logic, snapshots and clips | open the database — it only POSTs to the api |
| **maintenance** | retention deletes, `sqlite .backup` | touch camera rows or event content |
| **rtsp** (mediamtx) | RTSP paths | be exposed on the host: nothing outside the stack talks to it |
| **publisher** | looping a file into an RTSP path | exist in a real deployment — there the path is a camera |

Why the split is this shape: the worker is the only component that must restart often (a decoder hangs, a
model changes, memory pressure). If it also owned the database, every restart would risk a lock and lose
history. Keeping exactly **one** database writer is what makes `database is locked` impossible instead of
rare.

## 3. One event, step by step

| step | who | what happens | what is recorded |
|---|---|---|---|
| 1 | reader thread (per channel) | `cv2.VideoCapture` on the RTSP URL, drop-oldest when the analysis loop is behind | `frames_read`, `read_fps` |
| 2 | inference loop (shared) | take the newest frame of each channel, keep one frame out of `every_n` | `infer_ms` p50 per channel |
| 3 | detector | letterbox to 640, one ONNX session, 6 COCO classes, NMS | candidate boxes with confidence |
| 4 | tracker | greedy IoU association, 2 s max age | stable `track_id` |
| 5 | zone engine | anchor = bottom-centre of the box, point-in-polygon, FSM | `enter` / `dwell` / `exit` per (track, zone) |
| 6 | verify | hard gates: class allowed, confidence floor, zone coverage, min frames inside | `decision` + `evidence.reasons[]` |
| 7 | writer thread | draw zones + box + banner, encode JPEG, encode the 4 s clip from the pre-event buffer | `snap/<id>.jpg`, `clips/<ts>-<cam>-<track>.mp4` |
| 8 | api | store the row, fan out on the WebSocket | the event with all seven mandatory fields |
| 9 | console | prepend the row, flash the banner | — |

## 4. Decisions, with the alternative that lost

### D1 — One host, docker compose, not Kubernetes
The product this replicates publishes that it "runs only on a dedicated server", managed from a browser
A single on-premise box needs install-once, upgrade-in-place, run-24/7. A
scheduler buys nothing there.
**Rejected:** Kubernetes as the default (adds a control plane, an overlay network and a second failure domain
to a one-machine deployment). It is still shipped — `deploy/k8s/` — because the moment a site needs several
nodes or rolling upgrades without downtime, compose is the wrong tool. The report says which part of that
path was actually run on this machine and which part was not.

### D2 — One image, several commands
api, worker, maintenance and the demo publisher are the same image with a different `command`. One build, one
dependency set, no "works in the worker but not the api" class of bug.
**Rejected:** one image per service (four Dockerfiles drifting apart for no benefit).

### D3 — One inference loop for every channel, `every_n` per camera
Measured: 42 ms wall / 373 ms CPU per 640 frame on this CPU. Twenty frames per second across four channels
costs ~7.5 of 16 logical cores — the machine has room for *one* loop, not one per channel.
**Rejected:** a process per channel. It duplicates the model (159 MB RSS each), fights for the same cores, and
makes the total frame budget impossible to reason about.

### D4 — The anchor is the bottom-centre of the box, not its centre
A polygon drawn on the near lane is lower in the image than the far lane. The geometric centre of a far-lane
truck sits inside the near-lane polygon; its wheels do not. Using the centre produces a stream of phantom
near-lane intrusions at rush hour.
**Rejected:** box centre (visibly wrong on the sample road clip), box overlap ratio (needs a threshold per
scene, and a long bus overlaps every lane).

### D5 — Duplicate suppression is state, not a timer
Each track carries `inside_zone`, `inside_since`, `enter_emitted`, `dwell_sent`. `enter` fires once, `dwell`
fires once after 3 s, `exit` fires once. A re-entry inside the cooldown is counted as inside but not
announced — and a **suppressed enter keeps its exit silent too**, otherwise the log fills with exits that
never matched an entry and the counts stop meaning anything.
**Rejected:** a per-zone debounce timer (cannot tell two people from one person leaving and returning),
**rejected:** distance-to-last-centre heuristics (a busy scene defeats them).

### D6 — Encoding happens off the inference path
Snapshot JPEG + clip mp4 in a writer thread with a bounded queue. Measured cost of doing it inline: 20.6 →
15.6 FPS. When the queue is full the snapshot is dropped and counted, never the event.
**Rejected:** inline encoding (loses a quarter of the throughput exactly when it matters — a busy scene).

### D7 — The worker never opens the database
See §2. Two writers on one SQLite file is a lock bug waiting for the worst possible moment. The precise claim,
because "single writer" alone would be false: **the API is the only writer on the request path**, the worker holds
no handle at all, and `maintenance` connects on a timer with SQLite's busy timeout to prune and back up — that is
why it runs `Nice=10` and idle IO under systemd.
**Rejected:** the worker writing rows directly (fewer HTTP calls, and the api becomes a read-only viewer that
cannot enforce the schema).

### D8 — `frame.jpg` answers 204, not 404, before the first analysed frame
A camera registered a second ago has no frame; the worker needs ~2 s for the first one. A 404 paints a
broken-image icon in the console and looks like a fault. The console draws "waiting for the first frame".
**Rejected:** a placeholder JPEG (littering the path with fake evidence), **rejected:** blocking the request
until a frame exists (turns a UI nicety into a timeout).

### D9 — The API contract is the generated OpenAPI document
`docs/openapi.json` is committed and gated by Spectral (quality), Schemathesis (conformance against the real
app) and `oasdiff` (no silent breaking change). **Rejected:** a shell script of hand-written curl calls — it
proves today's examples and documents nothing.

### D10 — AI features go through the OpenAI-compatible API only
`AI_BASE_URL` + `AI_MODEL` + `AI_API_KEY`, `POST {base}/chat/completions`, JSON-schema responses. Any
compatible gateway works, and a test asserts the request shape against a mock.
**Rejected:** a provider-specific SDK or endpoint (unavailable offline, untestable, and it is the shape that
stops working when the account changes).

### D11 — One SQLite file, WAL, and a nightly `.backup`
The event volume of one site fits comfortably (hundreds of thousands of rows); WAL gives concurrent reads
during writes; `maintenance` keeps 7 rotated backups.
**Rejected:** Postgres on the same box (another daemon to install, monitor and back up, for a workload that
does not need it) — and the report names the exact condition that flips this decision (multi-node or
multi-writer).

## 5. Failure domains

| failure | blast radius | what the operator sees | recovery |
|---|---|---|---|
| one camera's RTSP dies | that channel only | `CHANNEL_LOST` → `CHANNEL_OPEN_FAILED` → retry with backoff → `CHANNEL_CONNECTED`, plus `ALERT_CHANNEL_DOWN` if no frame for 30 s | automatic; the reader thread reconnects forever |
| the publisher container dies | its channel(s) | same as above; the other channels keep decoding | `restart: unless-stopped` |
| the worker container dies | all analysis, no data loss | `ALERT_WORKER_SILENT` inside 15 s, `healthz` shows worker stale | container restart; cameras resume from the plan the api serves |
| the api dies | no writes, no console | browser WebSocket closes, container restarts, SQLite is WAL-safe | restart; events buffered nowhere on purpose (the worker's POST fails and is logged) |
| the disk fills | everything | `ALERT_DISK_*`, retention stops deleting | retention runs every 6 h; backups rotate; the runbook has the manual step |
| the worker exceeds its memory limit | that container | `OOMKilled` exit 137, `ALERT_OOM_KILL` with the cgroup probe | restart; the drill in `docs/ops-runbook.md` reproduces it on demand |
| the database is corrupted | history | api fails on start, backup is intact | restore the last `.backup` (see runbook) |

The point of the table: every row has an *observable* signal, not a hope.

### Why a second worker replica does not help (measured, this host)

Two replicas of the current image would poll the same `/api/plan`, decode the same four RTSP streams and run the
same detector on the same frames: **CPU doubles and the output does not change** — one measured worker with four
channels sits at 12.3 of 16 cores (665 MiB of a 1500 MiB limit), so a second would ask for 24 cores the box does
not have and emit a second snapshot per event. That is why `worker.replicas` is 1 and the strategy is `Recreate`.

Parallelism has to cut the *work*, not duplicate it: shard by camera. `WORKER_SHARD=i/N` filtering the plan by
`hash(camera_id) % N == i` gives N independent processes whose cost scales with channels, not with replicas —
roughly 3 cores and 100–200 MiB per channel at 640 px, with the model file shared through page cache instead of
copied per process. **Not implemented**: it is a code change to `worker.fetch_plan`, not a manifest flag, and the
systemd example that used to advertise it was deleted rather than left as a promise.

VRAM is not in that budget at all today — `onnxruntime` runs `CPUExecutionProvider` and the machine has no
discrete GPU. On a host with one, the shape inverts: one process should own the GPU and batch frames from every
camera, because a CUDA context per worker would cost VRAM per replica *and* leave the GPU under-used.

## 6. Why this order breaks when you scale — 8 → 80 → 10 000 channels

Measured facts on this host (16 logical cores, no discrete GPU): 0.373 CPU-s per 640-detection, 4 channels at
5 FPS ≈ 7.5 cores, decode ≈ 1 core per 4 channels at 720p30.

| channels | first thing that breaks | why | the fix that actually works |
|---|---|---|---|
| 8 | CPU (inference) | 8 × 5 FPS × 0.373 ≈ 15 cores, the whole box | drop to 512 (0.279 s) or reduce analysed FPS — and say so in the event policy, not in a slide |
| 16–32 | memory from frame buffering | every channel holds a ring buffer; unbounded queues turn a slow model into an OOM kill | bounded queues with drop-oldest (already in), `mem_limit`, one loop with `every_n` |
| 80 | disk IOPS and file counts | one JPEG + one mp4 per event × many events/s; ext4 on one disk | event rate policy (cooldown), retention, clip off by default at that scale, object storage |
| 300+ | the single SQLite writer | one writer means a serialized commit path | Postgres, events written by a queue consumer |
| 1000+ | decode and the RTSP connection count | 1000 `VideoCapture` clients, 1000 TCP sessions | shard workers by camera (`WORKER_SHARD=i/N` — **not implemented**; see §5), hardware decode, GPU |
| 10 000 | everything at once | no single box: the problem becomes scheduling, not inference | Kubernetes path + sharded workers + a real message bus; this repo's `deploy/k8s/` is the shape of that step, not the finished thing |

Stated plainly, because the exercise asks for the honest version: **this build is sized for one box and
tens of channels**. Beyond that the design still holds but the components change.

## 7. What was deliberately not built

GPU inference (no discrete GPU on this host; the iGPU has no supported CUDA/ROCm path here) · WebRTC/HLS
(MJPEG at 5 FPS is enough for "monitor on the web" and needs no extra signalling server) · person
re-identification (privacy, and not asked) · a VLM second-stage verifier — the product this mirrors has one;
this build records rule-based reasons instead, and the report states the cost and the condition for measuring
it rather than claiming it.
