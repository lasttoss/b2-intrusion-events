# B2 — intrusion event detection

[![ci](https://github.com/lasttoss/b2-intrusion-events/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/lasttoss/b2-intrusion-events/actions/workflows/ci.yml)

RTSP in, YOLOv8n detection, a region-of-interest state machine, and an event with its evidence out — plus a
console that lets a person check the system without reading a log or opening a shell.

One host, one compose file, one image. The API, the worker, the notifier and the demo publishers are the same
image with different commands, which is why the deployment has one thing to build and one thing to roll back.

Five processes in one image, and one of them owns the database — the split below is the design decision
everything else follows from.

![Container architecture: RTSP cameras feed the worker, which POSTs events to the api; the api is the only
writer of SQLite and ./out, serves the console over HTTP and WebSocket, and fills the outbox the notifier
delivers to a webhook.](docs/figures/architecture.png)

**Figure 1** — Containers, the direction of each call, and the single-writer rule. Solid accent = the event
path, blue = browser and notification traffic, dashed = maintenance, the demo-only input and the optional monitoring profile.

## What to open first

| what | file | why it exists |
|---|---|---|
| **Report** (2 A4 pages) | [docs/report/report.pdf](docs/report/report.pdf) | the eight questions the exercise asks, plus limitations and what I would change next |
| **Demo video** (116 s) | [docs/demo/console-demo.mp4](docs/demo/console-demo.mp4) | four channels live, an intrusion alert firing and clearing, evidence opened, filters, API |
| **Screenshots** | [console](docs/demo/shot-console.png) · [alert](docs/demo/shot-alert.png) · [evidence](docs/demo/shot-evidence.png) · [recovered](docs/demo/shot-recovered.png) · [Grafana](docs/demo/shot-grafana.png) | key frames from that recording, at full resolution |
| **Measurements** | [docs/measurements.md](docs/measurements.md) | FPS, latency, CPU, GPU/VRAM, memory — each number with the log it came from |
| **Raw runs** | [docs/logs/](docs/logs/) | 23 logs: benchmarks, the two drills, all three run paths, the contract fuzz |
| **AI usage log** | [docs/ai-log.md](docs/ai-log.md) | tool, model, version, eight exchanges where the first answer was wrong |
| **AI retrospective** (472 words) | [docs/retrospective.md](docs/retrospective.md) | what the model did well, what I had to verify by hand |
| **Sources** | [docs/sources.md](docs/sources.md) | 17 URLs with access dates |
| **Architecture** | [docs/architecture.md](docs/architecture.md) · [figure](docs/figures/architecture.png) | decisions, each with the alternative that lost |

## See it before installing it

[docs/demo/console-demo.mp4](docs/demo/console-demo.mp4) (116 s, recorded from a real run with four channels) shows the console end to end:
live tiles, the event table filling, one event opened with its annotated snapshot, four-second clip and JSON,
the filters, the alert banner with the activity ledger, and the same data over the API. It is recorded by
`scripts/demo-video.py` driving a real browser against a running stack — not a slideshow, and not a mock.

## Requirements

| | minimum | what this repository was measured on |
|---|---|---|
| CPU | 4 cores | AMD Ryzen 7 8845HS, 8C/16T |
| RAM | 6 GB (2 GB worker + everything else) | 22.8 GB |
| GPU | none | none — CPU inference with onnxruntime (iGPU was not used) |
| software | Docker 24+ with compose v2, `git`, `curl` | Docker 29.1.3, compose v2, kernel 7.0 |
| optional | Python 3.12 + node for `make verify` | used for the gates |

The model ships in the image (`models/yolov8n_640.onnx`, 13 MB, committed) so nothing downloads at start.

## Path A — compose (the default, and the one to start with)

```bash
git clone <this repo> b2-intrusion-events && cd b2-intrusion-events
cp .env.example .env
sed -i "s/^HOST_UID=.*/HOST_UID=$(id -u)/; s/^HOST_GID=.*/HOST_GID=$(id -g)/" .env   # the writers run as you
./scripts/fetch_data.sh --from /path/to/clips        # or drop the four clips into data/ yourself
make up                                              # creates ./out, builds, starts (2 min cold)
./scripts/seed.sh                                    # 4 cameras + 5 RoIs, safe to run twice
```

`make up` runs `scripts/preflight.sh` first: it creates `./out` — the bind-mount source for `/out` — owned by
you, because Docker would create a missing source as `root:root` and the api (running as `$HOST_UID`) could not
write `b2.db` into it. Use `make up` rather than a bare `docker compose up` on a fresh clone.

Then open <http://localhost:8090>. Within about ten seconds the tiles show annotated frames and the event table
starts filling. `curl -s localhost:8090/healthz` is the one-line answer to "is it alive".

What you should see if it is working:

- four tiles, each with a green `connected` chip and a read FPS (29.7, 13.0, 24.0, 24.0 on the sample clips)
- events with `enter` / `dwell` / `exit`, a class (`person`, `car`, `bus`, `truck`, `motorcycle`) and a confidence
- clicking a row opens the evidence pack: the annotated snapshot, the four-second clip, the event JSON and the
  activity lines from around that moment

To stop: `make down` or `docker compose --profile multi down` (state stays in `./out`). To wipe state: `make clean`.

### Bring your own camera

The publishers and mediamtx exist only to give you something to detect. For a real camera:

```bash
curl -s -X POST localhost:8090/api/cameras -H 'content-type: application/json' \
  -d '{"name":"Gate 1","rtsp_url":"rtsp://user:pass@10.0.0.11/Streaming/Channels/101","target_fps":5,"every_n":6}'
curl -s -X POST localhost:8090/api/zones -H 'content-type: application/json' \
  -d '{"camera_id":"<id from the previous call>","name":"Lane","polygon":[[0.05,0.60],[0.95,0.62],[0.95,0.98],[0.05,0.98]]}'
```

Zone points are **normalized** (0..1), so the same definition works on a 720p preview and the 4 MP main stream.
The worker picks the camera up within one poll (`CAMERA_POLL_S`, default 5 s) and you can keep the demo stack
or drop the publishers with `docker compose stop publisher publisher2 publisher3 publisher4`.

## Path B — bare metal (systemd)

For a server where Docker is not allowed, or where the model should own the whole CPU.

```bash
sudo deploy/systemd/install.sh /home/b2/b2-intrusion-events
sudo $EDITOR /etc/b2/api.env /etc/b2/worker.env       # API_BASE, MODEL, IMGSZ, API_TOKEN
sudo systemctl status b2-api b2-worker --no-pager
```

Two units, not one: restarting detection must not take the console down. `b2-maintenance.timer` runs retention
every six hours. The model path must point at a real file — `MODEL` is the variable, and the units are verified
with `systemd-analyze verify` (see `docs/containers.md` for exactly what was and was not exercised).

## Path C — Kubernetes (Helm)

```bash
kind create cluster --config deploy/k8s/kind.yaml
docker build -t b2-intrusion-events:dev -f app/Dockerfile .
kind load docker-image b2-intrusion-events:dev --name b2

helm install b2 deploy/helm/b2-intrusion-events -n b2 --create-namespace \
  --set image.tag=dev --set secret.apiToken="$(openssl rand -hex 24)"
kubectl -n b2 get pods
curl -s localhost:8095/healthz          # the chart's NodePort, mapped by deploy/k8s/kind.yaml
```

`helm lint` is clean, `helm template` renders 10 objects, and the install above was verified on this host: two
API pods, one worker, one notifier, `healthz 200` through the NodePort, a camera written through the API, and
the retention CronJob run by hand (`docs/logs/path-c-helm-20261130.log`). `helm uninstall b2 -n b2` removes it.

What a site actually changes is in `values.yaml` — image tag, `secret.apiToken`, `persistence.size`, retention
days, `demo.enabled`. `deploy/k8s/` still holds the same objects as plain YAML for a `kubectl apply -k` without
Helm; the two are kept in step by hand, so pick one per cluster, not both.

One worker replica on purpose (two would detect the same frames twice), `ReadWriteOnce` state volume on purpose
(SQLite has one writer), API at two replicas so a rollout does not blink the console. `deploy/k8s/demo.yaml` is
the demo input and should be deleted on a real site. Details and the reasoning: `docs/containers.md`.

### Deploy a built image (no build on the target)

The release workflow publishes `ghcr.io/<owner>/b2-intrusion-events` with tags `sha-<short>`, `dev` and, for a
release tag, `vX.Y.Z` and `latest`. On the server:

```bash
make deploy IMAGE=ghcr.io/lasttoss/b2-intrusion-events:v1.0.0
```

That pulls and starts the same stack the build path starts; `docker compose --profile multi down` is still the
way back. For Kubernetes, `deploy/k8s` defaults to the local tag because the validated path loads the image into
`kind`; point it at the registry with `kustomize edit set image b2-intrusion-events=ghcr.io/lasttoss/b2-intrusion-events:v1.0.0`
before `kubectl apply -k`.

## Configuration

Everything is a variable in `.env.example`, with the reason written next to it; `tests/test_env_parity.py`
fails if compose, the systemd examples and the code ever disagree. The ones that change behaviour:

| variable | default | what it does |
|---|---|---|
| `IMGSZ` | 640 | inference size. 512 costs 25 % less CPU per detection (measured) |
| `every_n` (per camera) | 6 | run the detector on every Nth frame. The single latency/CPU knob |
| `CLIP_SECONDS` / `CLIP_WIDTH` | 4 / 512 | evidence clip length and width, encoded off the inference path |
| `DECODE_THREADS` | 2 | FFmpeg threads per stream; raising it bought nothing and cost cores |
| `API_TOKEN` | empty | empty disables auth (demo on a closed network); set it anywhere reachable |
| `NOTIFY_TRANSPORT` | `log` | `log`, `webhook` or `kakao_work_webhook` |
| `EVENT_RETENTION_DAYS` / `SNAPSHOT_…` / `CLIP_…` | 90 / 30 / 7 | retention per artefact, run by `maintenance` (`ACTIVITY_RETENTION_DAYS` is 7) |

## API

`docs/openapi.json` is the contract and is generated from the code (`make openapi`), linted with Spectral and
fuzzed with Schemathesis in CI. The shortest useful tour:

```bash
curl -s localhost:8090/api/cameras            # registry + connection state + read FPS
curl -s "localhost:8090/api/events?limit=5"   # the event store, newest first
curl -s localhost:8090/api/events/<id>/evidence
curl -s localhost:8090/api/alerts             # what is wrong right now
curl -s localhost:8090/api/metrics            # Prometheus text
curl -s localhost:8090/api/debug/bundle -o bundle.tgz   # one tarball for a ticket, no secrets inside
```

An event carries `ts, camera_id, event_type, object_class, zone_id, confidence, frame_no, snapshot` plus
`decision (enter|dwell|exit)`, `track_id`, `clip` and `evidence.reasons[]` — the last one is what makes an event
explainable: it records which gate the detection passed (anchor inside the polygon, class allowed, frames over
the threshold, verification confidence).

## What reaches a phone

Events and **alerts** both leave the box. An event message says what was seen; an alert message says what broke,
how bad, with which numbers and which playbook step — because "the worker died" is the alert people learn to
ignore:

```
ALERT_OOM_KILL: CRITICAL · worker restarted after memory pressure 47s ago (boot boot-E)
gap_s=2.0 · peak_mem_pct=97.6 · previous_boot=boot-E · restarts_total=13
P5 → worker was killed at its memory limit; check CLIP_SECONDS/IMGSZ before restarting -> http://…/#alerts
```

That is the notifier's own output from this host (`docs/logs/notify-oom-20261130.log`), with
`NOTIFY_TRANSPORT=log`; `webhook` and `kakao_work_webhook` send the same text in a Kakao Work text block. Alerts
are deduped per code inside `NOTIFY_RENOTIFY_S` (300 s), so one OOM kill is one message and a flapping camera is
a count, not forty pings. `NOTIFY_MAX_PER_DAY` still applies.

## Monitoring (optional, off by default)

`/api/metrics` is always on; Prometheus and Grafana are not, because a demo box should not carry 700 MB of
containers nobody looks at. One command turns both on:

```bash
make monitor     # prometheus :9091   grafana :3000 (dashboard already provisioned)
make monitor-off # stop them, keep their volumes
```

Same objects without the make target: `docker compose -f compose.yaml -f deploy/monitor/compose.monitor.yaml
up -d`, or uncomment the two services sitting commented in `compose.yaml` and run `docker compose up -d`.
Grafana opens on the **B2 — intrusion events overview** dashboard with the data source already wired, read-only
and without a login on a closed network (`docs/demo/shot-grafana.png` is that page, from this host).

![Grafana dashboard: events per minute, channels up, worker seen, inference latency per channel, read FPS,
disk used, worker memory, active alerts](docs/demo/shot-grafana.png)

**Figure 2** — Ten panels over real metrics from the four-channel run: 63 events/min, 4/4 channels up, 38–51 ms
inference, 39 % disk, **OOM kills 0** (the counter, not the absence of a graph: a worker that died at 137 would
show it here and as `ALERT_OOM_KILL`).

Verified on this host: Prometheus target `b2-api` **up**, 31 series, **4 groups / 10 rules** loaded from
`deploy/monitor/alerts.yml`; Grafana `11.2.2` serving `/api/health` `ok` with the dashboard and data source
provisioned from file.

| group | rules | what firing means |
|---|---|---|
| `b2-channels` | `ALERT_CHANNEL_DOWN`, `ALERT_CHANNEL_FLAPPING`, `ALERT_INFER_SLOW` | a camera is gone, a camera is cycling, or inference is slower than the SLO |
| `b2-worker` | `ALERT_WORKER_SILENT`, `ALERT_MEMORY_PRESSURE` ×2, `ALERT_OOM_KILL`, `ALERT_API_MEMORY_PRESSURE` ×2 (12 rules in total) | no events arriving, worker memory above the warning or critical step, a container that actually died at 137, or the API itself filling up |
| `b2-pipeline` | `ALERT_NO_EVENTS` | the pipeline is up but silent — the failure that looks healthy |
| `b2-disk` | `ALERT_DISK_WARN`, `ALERT_DISK_CRIT` | clip retention is losing the race against ingest (85 % / 95 %) |

**The worker is where an OOM kill happens** — a model plus four decoders under a 2 GiB limit — and that is what
`ALERT_MEMORY_PRESSURE` / `ALERT_OOM_KILL` watch. The API is mostly I/O on a 1 GiB limit, so it is not the risk
the worker is; it also is not immune, because every open console tile is an MJPEG generator holding frames. Rather
than assume, `/api/metrics` publishes `b2_api_memory_pct` and `b2_api_streams` for the API's own cgroup, and
`ALERT_API_MEMORY_PRESSURE` fires at the same 85/95 steps. Both percentages are **working set**, not
`memory.current`: page cache for the model file and clip reads is reclaimable and the kernel takes it before it
kills anything, so counting it made the memory alert fire permanently on a healthy worker (measured: 96 % of the
limit by `memory.current`, 41 % by working set).

Every alert name is the same code the API emits in `/api/alerts`, so a page, a log line and a rule all say
`ALERT_CHANNEL_DOWN` and nothing has to be translated. On Kubernetes the same stack is
`--set monitoring.prometheus.enabled=true --set monitoring.grafana.enabled=true`; it is off in `values.yaml` for
the same reason it is off here.

## Measurements (all on this host, logs in `docs/logs/`)

| what | number | how |
|---|---|---|
| YOLOv8n 640, 16 threads, idle host | 41.4 FPS (24.2 ms p50, 373 ms CPU-s/frame) | `bench/bench_ort.py`, 300 frames |
| same, once the demo stack was also running | 15–23 FPS | the counter-example: load context is part of the number |
| four channels, `every_n=6` | 10.97 of 16 cores, ~40 events / 30 s | `docker stats` + `cpu.stat` over 5 s |
| four channels, `every_n` ignored (a bug) | 14.87 cores | the fix and the before/after: `docs/logs/every_n-*.log` |
| detection → event row | 60–120 ms p50 per channel at `every_n=6` | `b2_channel_infer_ms` on the console |
| container memory, 4 channels | 620–740 MB of a 1465 MB limit | `docker stats` |
| channel loss → recovery | 63 s (18 s after the source returned) | `docs/logs/drill-channel-loss-*.log` |
| OOM evidence chain | `OOMKilled=true exit=137`, boot-id chain, `ALERT_OOM_KILL` | `docs/logs/drill-oom-*.log` |

GPU: none used, nothing allocated. A discrete GPU would move inference off the CPU entirely, which for four
channels is the difference between 11 cores and ~2.

## Tests and gates

```bash
make verify        # eight gates, one exit code: lint, unit tests, contract drift, Spectral,
                   # Schemathesis, secret scan, compose validity (both files), alert rules (promtool)
make test-alerts   # promtool replays synthetic series against deploy/monitor/alerts.yml: does it fire?
make test          # pytest only
make openapi       # regenerate docs/openapi.json from the code
```

176 unit tests. `.github/workflows/ci.yml` runs the same gates on GitHub for every push to `dev`/`main`, in two
jobs (`lint-and-test`, `contract`); it has 60 green runs and 12 red ones on 2026-11-30, and each red run was a
defect fixed rather than a flake retried — a preflight test that only failed on a clean checkout, a stale
`docs/openapi.json`, and a heartbeat endpoint whose schema did not match what it accepted.

## When something looks wrong

`docs/ops-runbook.md` is a symptom → activity code → first action table. `docs/incident-response.md` has the
detection matrix with measured times, the triage tree and one playbook per alert. Every alert in the system has
a code, a threshold and a recovery criterion, because "it felt slow" is not an incident.

## The written submission

[docs/report/report.pdf](docs/report/report.pdf) is the two-page report (rebuild with `make report`);
[docs/ai-log.md](docs/ai-log.md) is the AI usage log, [docs/retrospective.md](docs/retrospective.md) the
retrospective, [docs/sources.md](docs/sources.md) the references with access dates.

## Layout

```
app/b2/        api.py (FastAPI + console) · worker.py (detect loop) · detect/tracker/zones/verify.py
                db.py (single writer) · notify.py (outbox) · maintenance.py (retention)
app/web/        the console: one HTML file, one CSS file, one JS file, no build step
bench/          throughput harness, the numbers in docs/measurements.md come from it
deploy/         systemd units + install.sh · k8s manifests + kind config
docs/           architecture · containers · ops-runbook · incident-response · measurements · logs/ · plans/
scripts/        verify.sh · seed.sh · fetch_data.sh · openapi.sh · publish-file.sh · add-camera.sh
tests/          176 tests: geometry, tracker, zones, verify, worker, maintenance, api (auth/health/media),
                notifier transport, asyncapi contract, env parity
```

## Licence and acknowledgements

MIT (see `LICENSE`). YOLOv8n weights via Ultralytics (AGPL-3.0 for the training code; the exported ONNX is used
here only for inference), onnxruntime (MIT), FastAPI (MIT), mediamtx (MIT).
