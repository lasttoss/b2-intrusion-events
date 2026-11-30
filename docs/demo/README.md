# Demo recording

`console-demo.mp4` (116 s) is recorded from the running stack, four channels, no editing beyond the pixel format:

```bash
docker compose --profile multi up -d && ./scripts/seed.sh
python3 scripts/demo-video.py            # needs: pip install playwright && playwright install chromium
ffmpeg -y -i docs/demo/console-demo.webm -vf scale=1280:-2 -c:v libx264 -crf 26 -pix_fmt yuv420p \
       docs/demo/console-demo.mp4
```

What it shows, in order: four annotated tiles with their read FPS and inference latency; the event table filling
with `dwell`/`enter`/`exit`; one event opened, with the snapshot, the playing clip and the JSON including
`evidence.reasons[]`; the class filter; a zone drawn on the image and saved from the console; then an alert
**on purpose** -- `docker compose stop publisher4` makes `ALERT_CHANNEL_DOWN` and `ALERT_CHANNEL_FLAPPING`
appear in the banner, with `CHANNEL_OPEN_FAILED` and `NOTIFY_SENT` in the activity ledger and the alert visible
in `/api/alerts`; finally the source is started again and the alert clears itself, no operator action.

Three stills come from the same run: `shot-console.png`, `shot-evidence.png`, `shot-alert.png` (the banner
firing) and `shot-recovered.png` (the banner gone).

The `.webm` is the raw Playwright output; the `.mp4` is the same thing in a format that plays everywhere.
