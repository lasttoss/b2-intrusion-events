# b2-intrusion-events Helm chart

One image, five commands: API with the console, detection worker, notifier, retention CronJob, and optional demo
publishers. The chart is the deployment path for a cluster; `deploy/k8s/` holds the same objects as plain YAML
for a `kubectl apply -k` without Helm.

```bash
helm install b2 deploy/helm/b2-intrusion-events -n b2 --create-namespace \
  --set image.tag=dev --set secret.apiToken="$(openssl rand -hex 24)"
```

## Values a site actually changes

| value | default | why you would touch it |
|---|---|---|
| `image.repository` / `image.tag` | `b2-intrusion-events:dev` | a registry tag for anything that is not a `kind load` box |
| `secret.apiToken` | empty (auth off) | empty is right on a closed demo network and wrong on a reachable one |
| `secret.notifyWebhookUrl` + `config.NOTIFY_TRANSPORT` | `""` / `log` | the moment notifications have to leave the box |
| `persistence.size` | `10Gi` | four channels at four-second clips grew ~28 GB in ten hours |
| `config.*_RETENTION_DAYS` | 90/30/7/7 | the disk budget, set in `app/b2/maintenance.py` |
| `demo.enabled` | `false` | loops sample clips through a mediamtx sidecar; off for a real site |
| `nodePort.enabled` | `true` | turn off once an Ingress fronts the API |
| `monitoring.prometheus.enabled` / `monitoring.grafana.enabled` | `false` | flip both and `helm upgrade` adds Prometheus scraping `<release>-api:8080/api/metrics` plus Grafana with the data source and the B2 dashboard already provisioned |

## What the chart refuses to make configurable

- **`worker.replicas: 1`.** Every replica would decode the same cameras and emit a second snapshot per event.
  Sharding needs a `WORKER_SHARD`/`WORKER_SHARDS` pair the code does not have. `strategy: Recreate` for the same
  reason: two workers must never overlap, not even during a rollout.
- **`persistence.accessMode: ReadWriteOnce`.** SQLite has one writer, so a second node sharing the volume buys
  nothing but a lock fight. Scaling past one node means Postgres plus object storage first.
- **`notifier.replicas: 1`.** Two pollers would race for the same outbox rows.

## Verified on this host

`docs/logs/path-c-helm-20261130.log` — `helm lint` clean, `helm template` renders 10 objects (and 14 with
`demo.enabled`, `autoscaling.enabled`, `podDisruptionBudget.enabled`), then a real `kind` install: 2 API pods
`Running`, worker and notifier `Running`, `GET /healthz` → `200` through the NodePort, a camera written and read
back through the API, and the CronJob triggered by hand (`kubectl create job --from=cronjob/…`) writing
`/out/backups/b2-<ts>.db` on the claim as uid 10001.

Two findings from that run. First, the claim is annotated `helm.sh/resource-policy: keep` (values
`persistence.keep: true`): without it `helm uninstall` deletes the only copy of the database, the snapshots and
the clips, and a reinstall inside the grace period schedules pods against a claim that is still terminating —
watched happen, then confirmed fixed (uninstall → claim `Bound` and untouched → reinstall → `healthz 200`).

Second, and fixed everywhere: the CronJob command was `python3 -m b2.maintenance --once`, and
`--once` has never existed — the job failed at every tick, and `docs/ops-runbook.md` and
`docs/incident-response.md` told a human to type the same broken command during an incident. One pass is the
default; `tests/test_maintenance.py` now pins both directions.

The alert rules are unit-tested with `promtool` (`make test-alerts`), which replays synthetic series and asserts
both that each rule fires and that a healthy stack fires nothing:

```bash
docker run --rm -v "$PWD/deploy/monitor:/t" --entrypoint promtool prom/prometheus:v2.55.1 \
  test rules /t/tests/alerts.test.yml      # SUCCESS: 10 rules, 10 cases
```

Monitoring on this chart was verified the same way: `--set monitoring.prometheus.enabled=true --set
monitoring.grafana.enabled=true`, six pods `Running`, Prometheus `4 groups / 10 rules` and target `b2-api up`,
Grafana serving `/api/health` `ok` with both data source and dashboard provisioned
(`docs/logs/path-c-helm-monitoring-20261130.log`). One bug only the cluster showed: Grafana was healthy and
provisioned nothing, because a ConfigMap volume is a flat directory — `/etc/grafana/provisioning` got
`datasource.yml`, not `datasources/prometheus.yml`. Two ConfigMaps with explicit `items` paths now, and the
`/api/datasources` response is the check, not the pod being `Running`.

## Troubleshooting

| symptom | cause |
|---|---|
| `ModuleNotFoundError: No module named 'b2'` | the image in the cluster is older than the package rename — `kind load docker-image b2-intrusion-events:dev` and `--set image.tag=dev` |
| `helm install` times out on `--wait` | `kubectl -n b2 logs -l app=b2-api --tail=40`; the first thing to check is the ConfigMap/Secret pair named in the pod spec |
| API pods restart-loop on `/out` permissions | the volume's `fsGroup` must be 10001 (`podSecurityContext.fsGroup`) |
