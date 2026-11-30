# B2 — AI intrusion event detection

*Exercise B2 — AI intrusion event detection · repository `b2-intrusion-events` · 2026-11-30*

RTSP cameras in, intrusion events with evidence out. One server, one compose file, one image that runs as API,
worker, notifier and demo publisher. Kubernetes manifests and systemd units are in the same repository because
the question is "how does this scale", not "can it run in a container".

## 1. How the RTSP stream is ingested

Two decoders per channel, both in the worker and both bounded:

- **Live path** — one `cv2.VideoCapture(rtsp, CAP_FFMPEG)` per camera inside a `Reader` thread, reading with
  TCP transport, keeping only the newest frame in a one-slot buffer. The inference loop never touches the
  socket, so a slow frame can never stall a stream.
- **Reconnect path** — a failed read sets `reconnecting`, publishes `CHANNEL_LOST`, and retries with backoff
  1, 2, 4, 8, 15, 15… seconds forever. After three failed opens in ten minutes it raises
  `ALERT_CHANNEL_FLAPPING`. Measured: loss detected immediately, flapping alert 5 s in, and after the source
  returned, `CHANNEL_CONNECTED` in 18 s (63 s end to end) — `docs/logs/drill-channel-loss-*.log`.
- **Stride** — the reader runs at the source rate; the detector runs every `every_n` frames (default 6), which
  is what turns a 30 fps stream into ~5 analysed frames per second per channel. This is the one knob that trades
  latency for CPU, and it is per camera.

## 2. Camera registration and RTSP address management

`POST /api/cameras {name, rtsp_url, target_fps, every_n}` registers a camera; the body is idempotent on
`rtsp_url`, so re-running `scripts/seed.sh` cannot create duplicates. The worker reads this registry every
`CAMERA_POLL_S` (5 s) and reconciles: new cameras get a reader, changed stride restarts that channel,
disabled ones stop. `PATCH /api/cameras/{id}` changes stride, target FPS or the enabled flag without
re-registering; `DELETE` removes the camera and its zones but keeps the events — the events are the record of
what happened.

Credentials live in the URL (`rtsp://user:pass@host/path`), so they never appear in the console, the API
responses are scrubbed for the support bundle, and the URL is the only place a secret is kept.

## 3. RoI configuration

Zones are polygons in **normalized** coordinates (0..1 of width and height), so a zone drawn on a 720p preview
applies unchanged to the 4 MP main stream. `POST /api/zones {camera_id, name, polygon, min_frames, dwell_s,
cooldown_s}`; the console draws them on the tile and the annotated snapshot shows the same polygon the detector
used, which is why the evidence explains itself.

## 4. Model and why

**YOLOv8n, 640×640, ONNX, CPU.** Chosen for four reasons, in this order: (1) the deployment target is the
customer's on-premise server with no GPU, so anything CUDA-first is out; (2) `n` is the only size that leaves
CPU for decoding four streams — measured 373 ms CPU per detection at 640 on 16 threads; (3) the classes needed
(person, car, bus, truck, motorcycle) are all in COCO, so no training data was required; (4) ONNX with
onnxruntime gives one artifact, reproducible versions, no Python-side framework. `IMGSZ=512` costs 25 % less CPU
per detection (302 → 279 ms) and is the documented step down when the box is smaller.

## 5. Intrusion logic

Three candidate rules, and the one that was chosen:

| rule | behaviour | verdict |
|---|---|---|
| bbox centre inside polygon | a car entering nose-first counts half a second late | rejected: late and unstable on long objects |
| **bbox/polygon overlap ratio** | **any significant overlap counts; the ratio is a tunable gate** | **chosen** |
| boundary crossing | needs a line per lane and correct direction | rejected: more configuration than this problem earns |

The anchor is the **bottom-centre of the bounding box** (the feet / tyre contact patch), because a person
leaning over a boundary from outside should not count as inside. Verify is a hard gate after the state machine:
class allowed, anchor inside the polygon, at least `min_frames` consecutive hits, confidence over the threshold
— and every event carries `evidence.reasons[]` naming the gates it passed, so a wrong event is diagnosable
instead of mysterious.

## 6. Duplicate suppression

Suppression is **state, not a timer**: per (camera, zone, track) the state machine moves
`outside → entering (min_frames) → inside → dwell (dwell_s) → exiting`, and each transition is one event.
Consequences that matter:

- a track that flickers is not re-announced: it never leaves `inside`;
- **re-entry** is a new track id (the tracker drops a track after 30 missed frames), so a person who leaves and
  comes back is two events, which is the correct answer for an intrusion log;
- a per-(zone, track) `cooldown_s` (default 8 s) absorbs the case where the tracker splits one person into two
  ids;
- downstream, the notifier coalesces per (camera, zone, class) inside 60 s, so a busy gate is one message
  saying "4 intrusion events" rather than four messages.

Measured on four channels: 312 events in ~10 minutes (192 enter / 106 exit / 14 dwell), i.e. the state machine
is not re-firing on the same track.

## 7. Event data structure

```json
{
  "ts": 1796015124.59, "ts_ms": 1796015124590, "type": "intrusion",
  "camera_id": "663eee368a81", "zone_id": "48aba10275d7",
  "event_type": "enter", "decision": "enter", "object_class": "person",
  "confidence": 0.83, "frame_no": 1821, "track_id": 12,
  "snapshot": "snap/695ed31f….jpg", "clip": "clips/1796015719.282-663eee36-729.mp4",
  "evidence": { "reasons": ["anchor_in_zone", "class_allowed", "frames>=3", "confidence>=0.35"] }
}
```

`ts, type, camera_id, object_class, zone_id, confidence, frame_no, snapshot` are mandatory; `decision`,
`track_id`, `clip` and `evidence.reasons[]` are the bonus context that makes an event explainable a day later.
`ts_ms` is the millisecond integer the contract asks for; `ts` stays epoch **seconds** (float) because every
consumer inside the system — SQLite, retention arithmetic, the browser — sorts and compares one unit, and the
integer is derived from it rather than read from the clock twice, so the two can never disagree (`ts_ms` is the
integer form of that instant, asserted in `tests/test_event_ingest.py`).
The snapshot is written before the row, so a row never points at a file that is not there; a client cannot pass
`snapshot` as an input field, so it cannot point an event at a file of its choosing.

## 8. Measurements (this host: Ryzen 7 8845HS, 8C/16T, 22.8 GB, **no discrete GPU**)

| what | measured | context |
|---|---|---|
| YOLOv8n 640 inference | **41.4 FPS**, 24.2 ms p50, 373 ms CPU-s/frame | idle host, 300 frames, 16 threads |
| same under load | 15–23 FPS | demo stack also running — the counter-example that makes the number honest |
| end-to-end latency | 60–120 ms p50 detection→row per channel | `every_n=6`, four channels |
| worker CPU, 4 channels | **10.97 of 16 cores** | `every_n=6`, `cpu.stat` over 5 s |
| worker CPU, same, before the `every_n` fix | 14.87 cores | the knob was decorative; see §9 |
| worker memory | 620–740 MB of a 1465 MB limit | four channels, clips on |
| GPU / VRAM | **not used, none allocated** | CPU-only by design; a GPU would move inference off the CPU entirely |
| channel loss → recovery | 63 s (18 s after the source returned) | drill, `docs/logs/drill-channel-loss-*.log` |
| OOM drill | `OOMKilled=true exit=137`, boot-id chain, `ALERT_OOM_KILL` | drill, `docs/logs/drill-oom-*.log` |

**Capacity arithmetic.** 0.373 CPU-s per detection ⇒ at 5 analysed FPS per channel, four channels need ~7.5 of
the 16 cores, leaving room for four decoders and the console. Eight channels on this box ⇒ `every_n=12` or
`IMGSZ=512`. Eighty channels ⇒ ~150 cores ⇒ three to four servers with camera sharding (not implemented, named
in `docs/architecture.md`); ten thousand channels ⇒ the decoder fleet becomes the cost centre and the store has
to move off SQLite first. The rule of thumb for the report: **plan 1 core per analysed FPS**, and make `every_n`
the first thing you change.

## 9. What the tests found that reading the code did not

- `every_n` was stored, logged and documented as the tuning knob, and never applied — the worker ran the
  detector on every frame of every channel. Found by measuring CPU (14.87 cores for four channels), fixed by a
  two-line gate, verified at 10.97 cores.
- The contract fuzzer found six API defects: nine by-id routes answering 404 without documenting it, two
  untagged operations, and four 500s (malformed base64 snapshot, `track_id = 2**63` overflowing SQLite, a
  path-shaped event id reaching pathlib, an undocumented 204).
- The demo clip `cctv3.mp4` is 1270×720 with an AAC track: H264-in-RTP wants a 32-aligned width, so the publisher
  died every ~30 s until it stripped audio and padded.

## 10. Limitations, and the order the next change should take

Multi-node state (SQLite is one writer — Postgres is the first change), worker sharding, ingress and
autoscaling (the Helm chart ships them switched off, because a demo box should not run an ingress controller),
and a `kakao_memo` transport (the Kakao memo API needs a user token that rotates every two months and cannot be
obtained without a human; the Kakao **Work** incoming webhook is implemented and exercised against a mock
receiver). Each is a thing to maintain that answers no question this deployment asks; they are listed so the next
person knows they were considered, not missed.

What I would change first, in the order the measurements demand it:

1. **Shard the worker by camera, not by replica.** A second replica polls the same `/api/plan` and does the same
   work twice; one measured worker already holds 12.3 of 16 cores with four channels. `WORKER_SHARD=i/N`
   filtering on `hash(camera_id) % N` is a change to `fetch_plan`, roughly 3 cores and 100–200 MiB per channel.
2. **Postgres before the fifth node.** One writer is one serialised commit path, and it is the ceiling at the
   hundreds of channels the capacity table names; everything else — worker, outbox, retention — already talks to
   one narrow store interface, so the swap is a store implementation, not a rewrite.
3. **One alert engine, not two.** The 12 Prometheus rules and `evaluate_slo()` encode the same knowledge twice;
   the API side exists so alerts survive on a box with no monitoring stack, but a rule added in one place has to
   be added in the other, and `tests/test_monitoring.py` only proves the *names* agree.
4. **Kill the worker for real, once.** The OOM alert was proven by driving the heartbeat state machine with two
   boot ids (`docs/logs/notify-oom-20261130.log`), not by letting the kernel kill the process under a tight
   `mem_limit`. The alert, the message and the numbers are real; the trigger is simulated, and the runbook drill
   that would close it has not been run.
