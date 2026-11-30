#!/usr/bin/env bash
# Regenerate docs/openapi.json from the code, without starting a server.
#
# The document is reviewed like source: it is committed, linted (Spectral) and diffed against the previous
# release (oasdiff) in CI. Generating it from the app object is what makes drift a test failure instead of
# a surprise for whoever codes against it.
set -euo pipefail
cd "$(dirname "$0")/.."

if [ -n "${PYTHON:-}" ]; then PY="$PYTHON"
elif [ -x .venv/bin/python ]; then PY=.venv/bin/python
else PY=python3; fi
DB_PATH=/tmp/b2-openapi-gen.db OUT_DIR=/tmp/b2-openapi-gen WEB_DIR=app/web SLO_WATCH_S=3600 \
  "$PY" - <<'PYGEN'
import json
import pathlib
import sys

sys.path.insert(0, "app")
from b2.api import app  # noqa: E402

doc = app.openapi()
pathlib.Path("docs/openapi.json").write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n")
ops = sum(1 for item in doc["paths"].values() for m in item if m in {"get", "post", "patch", "put", "delete"})
print(f"docs/openapi.json: {len(doc['paths'])} paths, {ops} operations")
PYGEN
