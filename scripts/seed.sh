#!/usr/bin/env bash
# Register the demo camera and two zones through the public API (no SQL, no manual file edits).
set -euo pipefail
API=${API:-http://localhost:8090}
CAM=$(curl -fsS -X POST "$API/api/cameras" -H 'content-type: application/json' \
  -d '{"name":"Road gate 1","rtsp_url":"rtsp://rtsp:8554/cam1","resolution":"1280x720","target_fps":5,"every_n":3}' \
  | python3 -c 'import json,sys;print(json.load(sys.stdin)["id"])')
echo "camera $CAM"
curl -fsS -X POST "$API/api/zones" -H 'content-type: application/json' -d "{
  \"camera_id\":\"$CAM\",\"name\":\"Near lane\",\"min_frames\":3,\"dwell_s\":3,\"cooldown_s\":8,
  \"polygon\":[[0.05,0.60],[0.95,0.62],[0.95,0.98],[0.05,0.98]]}" >/dev/null
curl -fsS -X POST "$API/api/zones" -H 'content-type: application/json' -d "{
  \"camera_id\":\"$CAM\",\"name\":\"Far lane\",\"min_frames\":3,\"dwell_s\":3,\"cooldown_s\":8,
  \"polygon\":[[0.20,0.42],[0.85,0.44],[0.90,0.58],[0.14,0.56]]}" >/dev/null
# the three optional demo channels get one zone each: a table that only ever shows one camera id
# looks like a system with one camera
i=2
for cam in "rtsp://rtsp:8554/cam2" "rtsp://rtsp:8554/cam3" "rtsp://rtsp:8554/cam4"; do
  CID=$(curl -fsS "$API/api/cameras" | python3 -c "
import json,sys
cam=[c for c in json.load(sys.stdin) if c['rtsp_url']=='$cam']
print(cam[0]['id'] if cam else '')")
  if [ -n "$CID" ]; then
    curl -fsS -X POST "$API/api/zones" -H 'content-type: application/json' -d "{
      \"camera_id\":\"$CID\",\"name\":\"Aisle $i\",\"min_frames\":3,\"dwell_s\":3,\"cooldown_s\":8,
      \"polygon\":[[0.05,0.35],[0.95,0.35],[0.95,0.95],[0.05,0.95]]}" >/dev/null
    echo "zone for $cam"
  fi
  i=$((i+1))
done
echo "zones created"
