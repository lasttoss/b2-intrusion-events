# Operations runbook

Symptom → the activity code that names it → the first action. Everything here is reachable from the console
and from `curl`; no step needs a database client.

## 1. Where to look first

| question | command |
|---|---|
| is the stack alive? | `docker compose ps` · `curl -s localhost:8090/healthz` |
| which channel is unhappy? | console grid (status chip per tile) · `curl -s localhost:8090/api/cameras` |
| what is alerting right now? | console banner · `curl -s localhost:8090/api/alerts` |
| what happened in the last 15 minutes? | console Activity panel · `curl -s "localhost:8090/api/activity?limit=200"` |
| give me everything about one event | click the row, or `curl -s localhost:8090/api/events/<id>/evidence` |
| give me a tarball for a ticket | console "Download debug bundle" · `curl -s localhost:8090/api/debug/bundle -o bundle.tgz` |
| numbers for a graph | `curl -s localhost:8090/api/metrics` (Prometheus text format) |

## 2. Symptom table

| symptom | activity code | first action |
|---|---|---|
| tile is grey, no frames | `CHANNEL_LOST` | check the source: `docker compose logs publisher<N>`; if it is a real camera, `ffprobe <rtsp url>` from the host |
| reconnect attempts visible, then success | `CHANNEL_OPEN_FAILED` → `CHANNEL_CONNECTED` | nothing: the reader retries with backoff (1, 2, 4, 8, 15, 15 s …) forever |
| repeated failures for the same channel | `ALERT_CHANNEL_FLAPPING` (≥3 failed opens in 10 min) | the source, not the worker. A demo source with an odd width is a known cause — see §5 |
| console banner red, channel nowhere | `ALERT_CHANNEL_DOWN` (no frame for 30 s) | as above; the alert clears itself on the first frame |
| inference slower than 150 ms p50 | `ALERT_INFER_SLOW` | too many channels for the CPU: raise `EVERY_N`, drop `IMGSZ` to 512, or remove a channel |
| no events at all although channels are connected | `ALERT_NO_EVENTS` (10 min) | the RoI is wrong, or nothing walks into it: open the console, draw the polygon again on the tile |
| worker container restarted, exit 137 | `WORKER_RESTARTED` · `ALERT_OOM_KILL` | memory limit hit: check `ALERT_MEMORY_*`, lower `CLIP_SECONDS`/`IMGSZ`, or raise `WORKER_MEM_LIMIT` |
| disk filling | `ALERT_DISK_*` | retention runs every 6 h; shorten `EVENT_RETENTION_DAYS`/`SNAPSHOT_RETENTION_DAYS` |
| events exist but no snapshots | `EVENT_POST_FAILED` | the api was down while events were produced; the worker logged each failure |
| notification never arrives | `NOTIFY_DEAD` · `NOTIFY_TOKEN_INVALID` | see `docs/incident-response.md` §notifications; `NOTIFY_TRANSPORT=log` is the safe fallback |

## 3. Restart and escalation

| action | command | what it costs |
|---|---|---|
| restart the analysis only | `docker compose restart worker` | ~2 s per channel to resume; no data loss (the api keeps the plan) |
| restart the api | `docker compose restart api` | console reloads; WAL-safe, no event loss |
| full stop, keep state | `docker compose --profile multi down` | nothing lost: `./out` holds the database, snapshots, clips, backups |
| wipe the generated state | `docker compose --profile multi down && make clean` | history is gone; only do this on a demo box |
| back up by hand | `docker compose exec maintenance python3 -m b2.maintenance --once` | writes `out/backups/b2-<ts>.db` |

Recovery criteria (what "healthy again" means, not "looks fine"):

1. every channel's `status` is `connected` and `fps > 0` for a minute;
2. `GET /api/alerts` shows no `critical`;
3. one event with a snapshot has been written since the restart (`GET /api/events?limit=1`);
4. `docs/logs/` has the drill log for whatever you just did.

## 4. Two drills you can rerun on demand

Both write their output to `docs/logs/` and are the source of the timings below.

```bash
# 1) kill a source and watch the detection, the retry ladder and the recovery
docker compose stop publisher2        # then watch the console / activity
docker compose start publisher2
# observed: CHANNEL_LOST at t0, retries at +1s, +2s, +4s, +8s, +15s, ALERT_CHANNEL_FLAPPING at +5s,
# CHANNEL_CONNECTED 18 s after the publisher came back (63 s after the loss). Log: docs/logs/drill-channel-loss-*.log

# 2) prove the OOM evidence chain (limit stays 1500m, the drill allocates past it)
MEMORY_PRESSURE_MB=4000 docker compose up -d --force-recreate worker
# observed: OOMKilled=true exit=137 restarts=3, activity MEMORY_DRILL_STARTED -> WORKER_RESTARTED ->
# ALERT_OOM_KILL with the boot id that died. Log: docs/logs/drill-oom-*.log
MEMORY_PRESSURE_MB=0 docker compose up -d --force-recreate worker    # back to normal
```

## 5. Known traps (each one cost real time here)

| trap | symptom | cause |
|---|---|---|
| demo source drops every ~30 s | ffmpeg `Error muxing a packet … Broken pipe` | the supplied `cctv3.mp4` is 1270×720 with an AAC track; H264-in-RTP wants a 32-aligned width and AAC copy can fail. The publisher now strips audio and pads/encodes odd widths (`worker.publish`) |
| `attempt to write a readonly database` | api crash-loops at start | a container wrote `out/b2.db` as root while the api runs as the host uid. Fix the uid (compose sets `user:` for every writer), or `rm` the root-owned file once |
| `up -d` without `--profile` | profiled services disappear | compose only manages the profiles it was told about: `--profile multi --profile monitor` when taking the stack down |
| container with no network after a failed `up` | `nslookup rtsp` → SERVFAIL | a leftover container started without its network: `docker compose down --remove-orphans` first, always |
| `frame.jpg` 204 | console tile shows "waiting for the first frame" | the camera was registered seconds ago; the worker needs ~2 s for the first analysed frame. 204 is deliberate (D8) |
| retention deletes nothing | disk keeps filling | backup rotation and retention only run from the `maintenance` service: `docker compose ps maintenance` |
