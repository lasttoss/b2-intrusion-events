# Demo recording

`console-demo.mp4` (89 s) is recorded from the running stack, four channels, no editing beyond the pixel format:

```bash
docker compose --profile multi up -d && ./scripts/seed.sh
python3 scripts/demo-video.py            # needs: pip install playwright && playwright install chromium
ffmpeg -y -i docs/demo/console-demo.webm -vf scale=1280:-2 -c:v libx264 -crf 26 -pix_fmt yuv420p \
       docs/demo/console-demo.mp4
```

What it shows, in order: four annotated tiles with their read FPS and inference latency; the event table filling
with `dwell`/`enter`/`exit`; one event opened, with the snapshot, the clip and the JSON including
`evidence.reasons[]`; the class filter; the alerts panel (empty, which is the healthy state) and the activity
ledger with `NOTIFY_SENT` lines; then `/api/events` and `/api/alerts` as raw JSON.

The `.webm` is the raw Playwright output; the `.mp4` is the same thing in a format that plays everywhere.
