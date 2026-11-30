#!/usr/bin/env bash
# Publish any video file on the host as an RTSP path, without editing compose.
# Usage: ./scripts/publish-file.sh /mnt/videos/gate.mp4 gate2 [name-of-file-inside-dir]
# The file's folder is mounted read-only at /data; the loop runs in its own container.
set -euo pipefail
HOST_PATH=$(readlink -f "${1:?host file path required}")
PATH_NAME=${2:?rtsp path name required, e.g. gate2}
DIR=$(dirname "$HOST_PATH")
FILE=$(basename "$HOST_PATH")
NAME="b2-src-${PATH_NAME}"
# derive the network and the image from the running stack instead of hardcoding this author's names
NET=${NET:-$(docker network ls --format '{{.Name}}' | grep -E '_default$' | grep -iE 'b2-intrusion|b2-intrusion-events' | head -1)}
IMAGE=${IMAGE:-$(docker compose config --images 2>/dev/null | head -1)}
API=${API:-http://localhost:8090}

[ -f "$HOST_PATH" ] || { echo "no such file: $HOST_PATH"; exit 1; }
docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --name "$NAME" --restart unless-stopped --network "$NET" \
  -v "$DIR:/data:ro" -e SRC="/data/$FILE" -e RTSP_URL="rtsp://rtsp:8554/$PATH_NAME" \
  "$IMAGE" python3 -m b2.worker publish >/dev/null

sleep 3
echo "published: rtsp://rtsp:8554/$PATH_NAME  (from $HOST_PATH, container $NAME)"
echo "register it with:"
echo "  curl -X POST $API/api/cameras -H 'content-type: application/json' \\"
echo "    -d '{\"name\":\"$PATH_NAME\",\"rtsp_url\":\"rtsp://rtsp:8554/$PATH_NAME\",\"target_fps\":5,\"every_n\":3}'"
