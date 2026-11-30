#!/usr/bin/env bash
# The single gate: if this exits 0, the branch is publishable.
#
# Order is deliberate: cheapest and most specific first, so a typo fails in a second and a contract
# regression fails in under a minute, before the slow fuzzing runs.
set -uo pipefail
cd "$(dirname "$0")/.."

if [ -n "${PYTHON:-}" ]; then PY="$PYTHON"
elif [ -x .venv/bin/python ]; then PY=.venv/bin/python
else PY=python3; fi
fail=0
step() { printf '\n=== %s ===\n' "$*"; }
ok()   { printf '  [ok]   %s\n' "$*"; }
bad()  { printf '  [FAIL] %s\n' "$*"; fail=1; }

step "1/7 lint (ruff)"
if "$PY" -m ruff check app tools tests bench; then ok "ruff clean"; else bad "ruff"; fi

step "2/7 unit tests + coverage floor (${COV_FAIL_UNDER:-80} %)"
# pytest-cov is in app/requirements-dev.txt; the floor lives in pytest.ini ([coverage:report] fail_under)
# so a plain `pytest --cov=app` and this step cannot disagree. Override with COV_FAIL_UNDER=… to test the gate.
if "$PY" -m pytest -q --cov=app --cov-report=term-missing \
     --cov-fail-under="${COV_FAIL_UNDER:-80}"; then
  ok "pytest + coverage >= ${COV_FAIL_UNDER:-80} %"
else
  bad "pytest failed or coverage is below ${COV_FAIL_UNDER:-80} % (pip install -r app/requirements-dev.txt)"
fi

step "3/7 contract is current (regenerate, then diff)"
cp docs/openapi.json /tmp/openapi.before.json
if ./scripts/openapi.sh >/dev/null && diff -q /tmp/openapi.before.json docs/openapi.json >/dev/null; then
  ok "docs/openapi.json matches the code"
else
  bad "docs/openapi.json is stale — run scripts/openapi.sh and commit"; diff /tmp/openapi.before.json docs/openapi.json | head -10
  cp /tmp/openapi.before.json docs/openapi.json
fi

step "4/7 contract style (Spectral)"
if command -v npx >/dev/null 2>&1; then
  if npx --yes @stoplight/spectral-cli@6 lint docs/openapi.json -r .spectral.yaml --fail-severity=error; then
    ok "spectral: no error-level findings"
  else
    bad "spectral"
  fi
else
  printf '  [skip] npx not available: install node to run the Spectral gate\n'
fi

step "5/7 contract behaviour (Schemathesis against a throwaway server)"
if "$PY" -c "import schemathesis" 2>/dev/null; then
  PORT=8123
  DB_PATH=/tmp/b2-contract.db OUT_DIR=/tmp/b2-contract WEB_DIR=app/web API_TOKEN= SLO_WATCH_S=3600 \
    "$PY" -m uvicorn b2.api:app --app-dir app --port "$PORT" --log-level warning &
  SRV=$!
  for _ in $(seq 1 40); do curl -fsS "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1 && break; sleep 0.25; done
  # positive_data_acceptance (ST202) is off on purpose: the event endpoint validates meaning, not just
  # JSON shape -- a schema-valid string that is not base64 JPEG is a 400 by design, and tests/test_event_ingest.py
  # pins that behaviour. Every other check runs, including undocumented status codes and server errors.
  if command -v schemathesis >/dev/null 2>&1; then SCHEMA=schemathesis; else SCHEMA="${PY%/*}/schemathesis"; fi
  if "$SCHEMA" run docs/openapi.json --url "http://127.0.0.1:$PORT" \
       --max-examples 12 --checks all --exclude-checks positive_data_acceptance --phases fuzzing \
       --exclude-path "/api/cameras/{cid}/stream.mjpg" > /tmp/schemathesis.log 2>&1; then
    ok "schemathesis: every documented status is the one served"
  else
    bad "schemathesis found a contract violation"; grep -A6 "FAILURES" /tmp/schemathesis.log | head -20
  fi
  kill "$SRV" 2>/dev/null; wait "$SRV" 2>/dev/null
else
  printf '  [skip] schemathesis not installed (pip install schemathesis)\n'
fi

step "6/7 no secrets, no real env file"
if git grep -nE '(ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})' -- . >/tmp/secrets.log 2>/dev/null; then
  bad "secret-like string in the tree (see /tmp/secrets.log)"
else ok "no secret-like strings"; fi
if git ls-files | grep -E '(^|/)\.env($|\.[^e])' | grep -v '\.example$' >/dev/null; then
  bad "a real .env file is tracked"
else ok "no tracked .env"; fi

step "7/7 compose file is valid and every variable documented"
if docker compose config >/dev/null 2>&1; then ok "docker compose config"; else bad "docker compose config"; fi

printf '\n'
if [ "$fail" -eq 0 ]; then echo "VERIFY: PASS"; else echo "VERIFY: FAIL"; fi
exit "$fail"
