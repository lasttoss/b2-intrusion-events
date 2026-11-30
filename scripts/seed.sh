#!/usr/bin/env bash
# Register the demo cameras and their RoI zones through the public API (no SQL, no file edits).
# Idempotent: a camera that already exists (same rtsp_url) is reused, so re-running does not create
# duplicates — a duplicated camera is two decoders on the same stream and a confusing console.
set -euo pipefail
API=${API:-http://localhost:8090}

existing() { curl -fsS "$API/api/cameras"; }

ensure_camera() {   # name rtsp_url -> id
  local name="$1" url="$2" id
  id=$(existing | python3 -c "
import json,sys
cams=[c for c in json.load(sys.stdin) if c['rtsp_url']=='$url']
print(cams[0]['id'] if cams else '')")
  if [ -z "$id" ]; then
    id=$(curl -fsS -X POST "$API/api/cameras" -H 'content-type: application/json' \
      -d "{\"name\":\"$name\",\"rtsp_url\":\"$url\",\"resolution\":\"1280x720\",\"target_fps\":5,\"every_n\":3}" \
      | python3 -c 'import json,sys;print(json.load(sys.stdin)["id"])')
    echo "camera $name ($id)" >&2
  else
    echo "camera $name exists ($id)" >&2
  fi
  printf '%s' "$id"
}

ensure_zone() {     # camera_id name polygon-json
  local cid="$1" name="$2" poly="$3"
  local have
  have=$(curl -fsS "$API/api/zones?camera_id=$cid" | python3 -c "
import json,sys
print(len([z for z in json.load(sys.stdin) if z['name']=='$name']))")
  if [ "$have" = "0" ]; then
    curl -fsS -X POST "$API/api/zones" -H 'content-type: application/json' -d "{
      \"camera_id\":\"$cid\",\"name\":\"$name\",\"min_frames\":3,\"dwell_s\":3,\"cooldown_s\":8,
      \"polygon\":$poly}" >/dev/null
    echo "zone $name" >&2
  else
    echo "zone $name exists" >&2
  fi
}

CAM1=$(ensure_camera "Road gate 1" "rtsp://rtsp:8554/cam1")
ensure_zone "$CAM1" "Near lane" '[[0.05,0.60],[0.95,0.62],[0.95,0.98],[0.05,0.98]]'
ensure_zone "$CAM1" "Far lane"  '[[0.20,0.42],[0.85,0.44],[0.90,0.58],[0.14,0.56]]'

# the optional channels: `docker compose --profile multi up -d` publishes these paths
CAM2=$(ensure_camera "Aisle 2"   "rtsp://rtsp:8554/cam2")
ensure_zone "$CAM2" "Aisle 2" '[[0.05,0.35],[0.95,0.35],[0.95,0.95],[0.05,0.95]]'
CAM3=$(ensure_camera "Factory 3" "rtsp://rtsp:8554/cam3")
ensure_zone "$CAM3" "Hall"    '[[0.05,0.35],[0.95,0.35],[0.95,0.95],[0.05,0.95]]'
CAM4=$(ensure_camera "Factory 4" "rtsp://rtsp:8554/cam4")
ensure_zone "$CAM4" "Bay"     '[[0.05,0.35],[0.95,0.35],[0.95,0.95],[0.05,0.95]]'

echo "seeded: 4 cameras, 5 zones"
