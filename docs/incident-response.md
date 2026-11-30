# Incident response — detection, triage, playbooks

The rule this document follows: an incident is something the system can **name**, with a measured threshold,
an owner and a recovery criterion. "It felt slow" is not an incident.

Every alert is also a notification: the outbox message carries the severity, the numbers the rule computed and
the **playbook id** below (`P5 → …`), so the phone copy and this page cannot disagree. Verify with
`docs/logs/notify-oom-20261130.log`.

## 1. Detection matrix (thresholds are in `app/b2/api.py :: SLO` and `deploy/monitor/alerts.yml`)

| code | severity | fires when | measured detection time here | first playbook |
|---|---|---|---|---|
| `ALERT_CHANNEL_DOWN` | critical | no frame for 30 s on an enabled camera | ≤31 s after the source stops | P1 |
| `ALERT_CHANNEL_FLAPPING` | warning | the 4th failed open in 10 min for one camera | 5 s after the 4th failure (drill: 11:37:51 → 11:37:56) | P2 |
| `ALERT_INFER_SLOW` | warning | inference p50 > 150 ms for two consecutive checks | ≤10 s | P3 |
| `ALERT_WORKER_SILENT` | critical | no worker heartbeat for 15 s | ≤15 s | P4 |
| `ALERT_OOM_KILL` | critical | the worker restarted and its boot id changed after memory pressure | immediately at restart (drill: `oom=true exit=137` at 11:42:57) | P5 |
| `ALERT_MEMORY_PRESSURE` | warning at ≥85 %, critical at ≥95 % | container memory as a share of its cgroup limit | ≤5 s | P5 |
| `ALERT_NO_EVENTS` | warning | channels connected, zero events for 10 min | 10 min | P6 |
| `ALERT_DISK_WARN` / `ALERT_DISK_CRIT` | warning at ≥85 % used, critical at ≥95 % | used space on the volume holding `/out` | ≤6 h (maintenance loop) | P7 |
| `NOTIFY_DEAD` | warning | an outbound alert failed after its retries | per retry ladder (5 s → 15 min) | P8 |

Two of those times are from drills on this box (logs in `docs/logs/drill-*.log`), the rest are the polling
interval of the watcher, stated as such rather than measured.

## 2. Triage tree

```
a channel has no frames
├── does the publisher/container run healthy?      docker compose ps · docker compose logs publisher<N>
│   ├── no  → P2 (source problem)
│   └── yes → ffprobe the RTSP URL from the host
│             ├── fails  → P2 (transport/credential/path)
│             └── works  → P4 (worker stuck: restart it, then read the boot id chain)
└── does another channel on the same host work?
    ├── yes → per-channel problem (P2/P3)
    └── no  → host problem (CPU/memory/disk: P3, P5, P7)

events stopped but channels are green
├── is the RoI polygon still on the image?      console → click tile → redraw
├── is every camera's `every_n` sane?           GET /api/cameras
└── did the class filter change?                verify gates record the reason: evidence.reasons[]
```

## 3. Playbooks

**P1 — channel down.** Confirm with `GET /api/cameras` (`status`, `fps`, `last_error`). Check the source. If
the source is a real camera, `ffprobe` it from the host; if it is the demo publisher, read its log for
`Broken pipe` (see the runbook trap table). Do nothing that restarts the worker — it already reconnects.

**P2 — flapping source.** Read the publisher log first, not the worker log. The known demo cause is an
odd-width clip with an audio track; the publisher now strips audio and pads to a 32-multiple. If it is a real
camera, the usual causes are a wrong path, an expiring token, or a bandwidth ceiling.

**P3 — CPU saturation.** `GET /api/metrics` → `b2_channel_infer_ms`. Raise `EVERY_N` for the noisiest camera,
or drop `IMGSZ` from 640 to 512 (measured: 0.373 → 0.279 CPU-s per detection, 25 % cheaper). Re-measure after
the change; do not "feel" it.

**P4 — worker silent.** `docker compose ps` for the restart count, then the boot-id chain in the activity log
(`WORKER_BOOT` → `WORKER_RESTARTED` marks a restart and names the boot that died). If the restarts are OOM
kills, go to P5.

**P5 — memory / OOM.** The evidence chain is deliberate: cgroup `memory.events` (`oom_kill`),
`memory.current`/`memory.max`, the boot id, and the alert context. Reproduce with the drill in the runbook,
then reduce `CLIP_SECONDS` (a 4 s 512-wide clip is ~8 MB per camera) or lower the analysed FPS.

**P6 — no events.** Open the console, look at the tile: does the polygon still sit on the lane? The verify
stage records why a candidate was rejected (`evidence.reasons[]`), so a burst of rejects with
`class_not_allowed` or `zone_coverage` names the fix.

**P7 — disk.** `docker compose exec maintenance python3 -m b2.maintenance` runs retention by hand.
Then check what grew: `du -sh out/*`. Snapshots and clips dominate; shorten their retention first.

**P8 — notifications.** `NOTIFY_TRANSPORT=log` is the safe fallback and always works. A webhook that answers
4xx will retry and then go `NOTIFY_DEAD`; the event itself is never lost, only the delivery.

## 4. Recovery criteria

An incident is closed when: the alert is gone from `/api/alerts`, the channel shows `fps > 0` for a minute,
one new event with a snapshot exists, and the drill log or the bundle is attached to the ticket.

## 5. Severity, in the same scale as code review

Blocker = an operator cannot see that something is broken (an alert that never fires) · Critical = data loss
or a silent wrong result · Major = degraded but visible · Minor = cosmetic. Only Blocker and Critical page
anyone; the rest is a ticket.

## 6. Postmortem template (five lines, no prose)

```
what broke:
first signal (code + time from the log):
what the operator did:
root cause (mechanism, not blame):
the change that stops it happening again (with the check that proves it):
```
