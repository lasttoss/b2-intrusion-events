# Demo recording

`console-demo.mp4` (116 s) is recorded from the running stack, four channels, no editing beyond the pixel format:

```bash
docker compose --profile multi up -d && ./scripts/seed.sh
python3 scripts/demo-video.py            # needs: pip install playwright && playwright install chromium
ffmpeg -y -i docs/demo/console-demo.webm -vf scale=1280:-2 -c:v libx264 -crf 26 -pix_fmt yuv420p \
       docs/demo/console-demo.mp4
```

What it shows, minute by minute. The timestamps were read off the recording, so they are where the frame actually
is, not where the script hoped it would be.

| at | what is on screen | what to look at |
|---|---|---|
| 0:00 | four annotated tiles, `connected`, read FPS and inference latency per tile | the boxes and the zone polygon are drawn by the worker, not by the browser; the header carries host load and used memory |
| 0:10 | the event table filling | `TIME · CAM · EVENT · CLASS · CONF · ZONE · SCORE · SNAP`, arrivals in real time |
| 0:22 | **one event opened** — this is the frame to pause on | annotated snapshot with the zone and the box, the 4-second clip playing (`0:00 / 0:04`), and the JSON: `ts`, `camera_id`, `event_type`, `object_class`, `confidence`, `frame_no`, `track_id`, `decision`, `evidence.reasons[]` |
| 0:35 | filters | by camera, class and time window; the counts per event type are above the table |
| 0:55 | a zone drawn on a live tile and saved | `Zone saved. It is live within one plan poll (5 s)` — the RoI is configured in the console, no config file |
| 1:00 | **an alert, on purpose** | `docker compose stop publisher4`: `WARNING ALERT_CHANNEL_FLAPPING — Factory 4: 20 failed opens in 10 min`, the tile turns `reconnecting`, and the activity ledger shows `CHANNEL_OPEN_FAILED` with its backoff |
| 1:36 | the same channel escalates | `CRITICAL ALERT_CHANNEL_DOWN — Factory 4: channel reconnecting`, `NOTIFY_SENT` beside it — this is the pair that reaches a phone |
| 1:45 | the source comes back | the alert clears by itself, no operator action (see `shot-recovered.png`) |

Then the same data over the API: `/api/alerts` and `/api/events`.

Three stills come from the same run: `shot-console.png`, `shot-evidence.png`, `shot-alert.png` (the banner
firing) and `shot-recovered.png` (the banner gone).

The `.webm` is the raw Playwright output; the `.mp4` is the same thing in a format that plays everywhere.
