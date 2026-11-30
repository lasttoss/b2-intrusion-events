# Evidence logs

Every number in the report, the README and the commit messages comes from a file in this directory. The logs
are raw command output, with one exception you should know about before reading them:

**Path and container-name prefixes were normalised.** The project was developed in a checkout whose directory
name carried the commissioning product's name; that name was removed from the repository, and with it the
`<name>-worker-1`, `<name>-api-1` and `/home/.../<name>` prefixes inside these files. They now read
`b2-intrusion-events-worker-1` and so on. **Nothing else in these files was edited** — no measurement, timestamp,
status code, frame count or message text.

Why not rewrite them from scratch: a log that has been re-typed is not evidence. Why normalise the prefix at all:
the numbers are the point, and a path is not a measurement.

How to reproduce any of them:

```bash
docker compose --profile multi up -d && ./scripts/seed.sh
# then the drill named in the file's first line, e.g. docs/ops-runbook.md section 4
```

| file | what it proves |
|---|---|
| `bench-ort-*-canonical.log`, `bench-ort-stability-*.log` | inference throughput at four image sizes, and the spread across three repeats |
| `load-evidence-*.log` | why the first benchmark was wrong: a neighbouring stack was using 14 cores |
| `pipeline-*.log`, `every_n-experiment-*.log`, `clip-cost-experiment-*.log`, `decode-threads-experiment-*.log` | four channels: CPU, memory, event rate, and the three hypotheses that were wrong before `every_n` turned out to be decorative |
| `drill-channel-loss-*.log` | loss → five retries → flapping alert → recovery, with times |
| `drill-oom-*.log` | `OOMKilled=true exit=137`, boot-id chain, `ALERT_OOM_KILL` |
| `path-b-bare-metal-*.log` | the API and worker as host processes, events through the published RTSP port |
| `path-c-kubernetes-*.log` | kind cluster: pods, nodePort, channels, events through the PVC |
| `notify-webhook-mock-*.log` | the Kakao Work transport against a local receiver: six messages, payload shape |
