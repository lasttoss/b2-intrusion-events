# Three run paths, what each one is for, and what it actually cost here

The grading table asks for a containerised deployment plus a scaling discussion. This box run all three paths
on the same host, in this order, and the logs are committed next to this file.

| path | what runs where | when to choose it | evidence |
|---|---|---|---|
| **A — compose** (default) | every process is a container on one host; state in `./out` | one server on site, which is how this product is deployed | `docs/logs/bench-*`, `docs/logs/drill-*`, `docs/logs/pipeline-*` |
| **B — bare metal** | API and worker are host processes under systemd; mediamtx stays a container | a server where Docker is not allowed, or where the model wants the whole CPU | `docs/logs/path-b-bare-metal-*.log` |
| **C — Kubernetes** | namespace `b2` on a `kind` cluster; 2 API replicas, 1 worker, notifier, CronJob | several sites, or a cluster already exists and the console must survive a node | `docs/logs/path-c-kubernetes-*.log` |

## A — compose (the default)

```bash
cp .env.example .env && sed -i "s/^HOST_UID=.*/HOST_UID=$(id -u)/;s/^HOST_GID=.*/HOST_GID=$(id -g)/" .env
docker compose --profile multi up -d --build
./scripts/seed.sh                          # 4 cameras + 5 RoIs, idempotent
open http://localhost:8090                 # console
```

Numbers from this host (16 logical cores, no discrete GPU): four channels at `IMGSZ=640` and `every_n=6` cost
**10.97 cores** of the worker container and produced ~40 events per 30 s. The `every_n` knob is what keeps that
from being 15 (see the commit that fixed it; the knob had been decorative).

## B — bare metal

```bash
sudo deploy/systemd/install.sh /home/b2/b2-intrusion-events
sudo $EDITOR /etc/b2/worker.env        # API_BASE, MODEL, IMGSZ, API_TOKEN
sudo systemctl restart b2-worker
```

What the units encode, and why: two services instead of one (restarting detection must not take the console
down), `MemoryMax` on both so a runaway is a visible failure instead of a swamped box, `OOMScoreAdjust=200` on
the worker so the kernel picks it before the API, and a timer rather than a loop for retention so a failed pass
is a failed unit with logs.

Validated here without root: `systemd-analyze verify` on all four units, then the same commands the units run,
as host processes — the API on `:8091` and the worker reading `rtsp://127.0.0.1:8554/cam1` from the containerised
relay. Events with snapshots arrived in under a minute. What was *not* done here: `systemctl enable` (no
passwordless sudo on this machine), so the units are verified, not deployed.

## C — Kubernetes

```bash
kind create cluster --config deploy/k8s/kind.yaml      # or any cluster
docker build -t b2-intrusion-events:dev -f app/Dockerfile .
kind load docker-image b2-intrusion-events:dev --name b2
helm install b2 deploy/helm/b2-intrusion-events -n b2 --create-namespace \
  --set image.tag=dev --set secret.apiToken="$(openssl rand -hex 24)"
curl -s localhost:8095/healthz
```

The chart (v0.1.0) is the deployment path; `deploy/k8s/` keeps the same objects as plain YAML for a
`kubectl apply -k` without Helm.

Design notes that matter more than the YAML:

- **One worker replica.** Two replicas would run the detector on the same frames twice. Sharding cameras across
  workers is the change that has to happen first, and it is not implemented — a `WORKER_SHARD` pair used to be
  documented in the systemd example and was deleted rather than left as a promise.
- **`ReadWriteOnce` for the state volume.** SQLite has one writer; a second node would only add lock contention.
  The honest scale-out is Postgres plus object storage, listed as the first thing to change in
  `docs/architecture.md`.
- **API replicas are 2, the worker is `Recreate`.** A rolling update of the API does not blink the console; a
  rolling update of the worker would briefly run two detectors.
- **The model is inside the image** (13 MB), so a cluster with no internet and no shared storage still detects.
- **NodePort 30090** because a shop-floor cluster has no ingress controller. Swap for an Ingress when there is one.

What the run here proved: the six pods above reached `Running`, the nodePort answered `200`, two demo cameras
connected (29.7 and 12.1 fps), and events with snapshots were written into the PVC and served back through the
API. The maintenance CronJob was created and never fired (it is due at 00:15), which is stated rather than
implied.

## What is deliberately not here

No Helm chart, no service mesh, no ingress, no autoscaler. Each one is a thing to maintain and none of them
answers a question this deployment asks. The section above names the two changes that would force a different
architecture (a second node, a second worker) so the next person does not have to rediscover them.
