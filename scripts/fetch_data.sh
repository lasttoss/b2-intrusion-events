#!/usr/bin/env bash
# Put demo footage where the publishers expect it, and say what is missing if it is not there.
#
# The clips are not in git (they are tens of megabytes and they are not ours to redistribute); the exam
# pack or any camera recording works. This script is the one place that knows the file names the compose
# file references, so nobody has to read compose.yaml to find out why publisher1 keeps restarting.
set -euo pipefail
cd "$(dirname "$0")/.."

DEST="${DATA_DIR:-data}"
FROM=""
ZIP=""
for arg in "$@"; do
  case "$arg" in
    --from) shift; FROM="${1:-}";;
    --from=*) FROM="${arg#*=}";;
    --zip) shift; ZIP="${1:-}";;
    --zip=*) ZIP="${arg#*=}";;
    -h|--help) sed -n '2,6p' "$0"; exit 0;;
  esac
done

# name : what it is used for
REQUIRED=( "Road_2.mp4:lane gate, person and vehicle traffic" "cctv3.mp4:aisle camera, 1270x720 (odd width, tests the publisher)" "factory1.mp4:factory floor, wide view" "factory2.mp4:second factory view" )

mkdir -p "$DEST"

# a zip is how the material usually arrives: unpack it somewhere temporary and copy only the four known names
if [ -n "$ZIP" ]; then
  [ -f "$ZIP" ] || { echo "no such zip: $ZIP"; exit 1; }
  TMP_UNZIP="$(mktemp -d)"
  trap 'rm -rf "$TMP_UNZIP"' EXIT
  echo "unpacking $ZIP"
  unzip -q -o "$ZIP" -d "$TMP_UNZIP" || { echo "unzip failed: $ZIP"; exit 1; }
  # the archive may nest the clips one or two directories deep
  for entry in "${REQUIRED[@]}"; do
    name="${entry%%:*}"
    found="$(find "$TMP_UNZIP" -name "$name" -type f -print -quit)"
    [ -n "$found" ] && cp "$found" "$DEST/$name" && echo "copied  $name <- ${found#"$TMP_UNZIP"/}"
  done
fi
missing=()
for entry in "${REQUIRED[@]}"; do
  name="${entry%%:*}"; purpose="${entry#*:}"
  if [ ! -s "$DEST/$name" ] && [ -n "$FROM" ] && [ -s "$FROM/$name" ]; then
    cp "$FROM/$name" "$DEST/$name"
    printf 'copied  %-14s <- %s\n' "$name" "$FROM/$name"
  fi
  if [ -s "$DEST/$name" ]; then
    if command -v ffprobe >/dev/null 2>&1; then
      read -r w h fps dur <<<"$(ffprobe -v error -select_streams v:0 -show_entries stream=width,height,avg_frame_rate:format=duration \
        -of default=nw=1:nk=1 "$DEST/$name" | paste -sd' ' - | awk '{print $1, $2, $3, $4}')"
      printf 'ok      %-14s %sx%s  %s  %.0fs  (%s)\n' "$name" "$w" "$h" "${fps}" "${dur:-0}" "$purpose"
    else
      printf 'ok      %-14s (%s)\n' "$name" "$purpose"
    fi
  else
    missing+=("$name ($purpose)")
  fi
done

if [ "${#missing[@]}" -gt 0 ]; then
  cat <<MSG

missing demo footage:
$(printf '  - %s\n' "${missing[@]}")

two ways forward:
  1. point this script at the folder that holds them:      scripts/fetch_data.sh --from /path/to/clips
  2. register a real camera instead and skip the publishers entirely (see README "bring your own camera")

The stack still starts with fewer clips: compose only needs the file a publisher is given.
MSG
  exit 1
fi
echo "all demo footage present in $DEST/"
