#!/usr/bin/env bash
# Register a camera (real RTSP camera, NVR channel, or a path created by publish-file.sh).
# Usage: ./scripts/add-camera.sh "Gate 1" rtsp://user:pass@10.0.0.11:554/Streaming/Channels/101
set -euo pipefail
NAME=${1:?camera name required}
URL=${2:?rtsp url required}
EVERY_N=${3:-3}
API=${API:-http://localhost:8090}

curl -fsS -X POST "$API/api/cameras" -H 'content-type: application/json' \
  -d "{\"name\":\"$NAME\",\"rtsp_url\":\"$URL\",\"target_fps\":5,\"every_n\":$EVERY_N}" \
  | python3 -c 'import json,sys; c=json.load(sys.stdin); print("camera", c["id"], c["name"])'
echo "the worker picks it up within 5 s (activity log: CAMERA_ADDED)"
