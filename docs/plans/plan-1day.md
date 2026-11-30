# PLAN — one working day: branches, 11 commits, CI/CD, ordered by the grading table

Window: **2026-11-30 11:25 → 20:30 ICT** (submit tonight) · **2026-12-01 07:00–08:00** (single allowed
resubmission) · hard deadline **09:00**.
Fresh build in `~/projects/dungtt/b2-intrusion-events`; `~/projects/dungtt/b2-zone-events` is reference only — code may
be ported, numbers may not (everything is re-measured here, every claim carries a log).

## Branch model (standard shape: main / dev / feature)

```
main   ──●───────────────────────────●─────────────  v1.0.0 (submission state, ff-only)
          \                         /
dev    ────●──●──●──●──●──●──●──●──●                 v0.1.0-dev … v0.7.0-dev (squash-merged stages)
            \  \  \  \  \  \  \  \ 
feat/*      c1 c2 c3 c4 c5 c6 c7 c8                  one short-lived branch per stage
```

- `feat/*`, `test/*`, `docs/*`, `chore/*` — one per stage, short-lived, squashed into `dev`
  (`git merge --squash`), so **one commit per stage** = the 11 commits below. Nothing else lands on `dev`.
- `dev` → `main` **fast-forward only**, once, at submission time.
- Gates before a stage merge: CI green **and** that stage's `scripts/verify.sh` line.
- `-dev` tags are annotated, English, and their message states the evidence (log file + number).
- Local-first: the GitHub repo does not exist yet, so merges happen locally with `--squash`; the same rule
  (PR + green checks + squash) applies from the first push onward, and branch protection is enabled then.

## Commit plan — 11 commits, one per technical unit

| # | branch | type + scope | message | contains | tag on dev |
|---|---|---|---|---|---|
| 1 | `chore/skeleton` | `chore(repo)` | project skeleton, pinned deps, env templates, AI diff review and CI skeleton | `.gitignore` `.dockerignore` `Makefile` `app/requirements.txt` `.env.example` `app/b2/llm.py` (OpenAI-compatible client) `tools/ai_diff_review.py` `.githooks/pre-commit` `tests/test_llm.py` `deploy/k8s/secret.example.yaml` `deploy/systemd/*.env.example` `LICENSE` `.github/workflows/ci.yml` (lint+test) minimal README | — |
| 2 | `feat/bench` | `feat(bench)` | ONNX and RTSP throughput harness with raw logs and the device block | `bench/*.py` `docs/measurements.md` `docs/logs/bench-*.log` | — |
| 3 | `feat/detect` | `feat(detect)` | YOLOv8n detector, IoU tracker, RoI state machine, hard-gate verification | `app/b2/{detect,tracker,zones,verify,geometry}.py` + tests | — |
| 4 | `feat/core` | `feat(b2)` | camera API, event store, single-inference worker, snapshots, RTSP loop | `app/b2/{api,db,worker,annotate}.py` `compose.yaml` `scripts/{seed,publish-file,add-camera}.sh` `models/yolov8n_640.onnx` `docs/openapi.json` | **v0.1.0-dev** |
| 5 | `feat/console` | `feat(console)` | grid, event table with filters, alert banner, WebSocket push, RoI editor | `app/web/*` `docs/screenshots/*` | **v0.2.0-dev** |
| 6 | `docs/design` | `docs(design)` | architecture: roles, one event step by step, decisions with rejected alternatives, failure domains | `docs/architecture.md` | **v0.3.0-dev** |
| 7 | `feat/ops` | `feat(ops)` | activity log, alerts, metrics, retention and a real fault drill | `app/b2/{maintenance,meminfo}.py` `scripts/fault-drill.sh` `docs/{ops-runbook,incident-response}.md` `docs/logs/drill-*.log` | — |
| 8 | `feat/deploy` | `feat(deploy)` | three run paths on one host: compose, bare metal, Kubernetes (kind), image on ghcr | `deploy/k8s/*` `deploy/systemd/*` `docs/containers.md` `docs/logs/{kind,systemd}-*.log` | **v0.4.0-dev** |
| 9 | `test/repro` | `test(repro)` | OpenAPI contract gates, env parity, clean-clone verify and image publishing | `.spectral.yaml` `tests/test_{openapi_conformance,env_parity}.py` `scripts/verify.sh` `scripts/fetch_data.sh` `.github/workflows/{ci,release}.yml` README completed | **v0.5.0-dev** |
| 10 | `docs/report` | `docs(report)` | report, AI usage log, retrospective and sources | `docs/report.{md,pdf}` `docs/ai-usage-log.md` `docs/ai-retrospective.md` `docs/sources.md` `docs/demo/` | **v0.6.0-dev** |
| 11 | `feat/notify` | `feat(notify)` | KakaoWork webhook delivery with outbox, coalescing and quota guard | `app/b2/notify.py` `scripts/mock-kakaowork.py` `tests/test_notify.py` `docs/logs/notify-*.log` | **v0.7.0-dev** |
| ✓ | `dev → main` | merge | release the submission state | — | **v1.0.0** on main |

Rules: each commit builds and its tests pass; a measured number and its log never split across commits;
scratch work is `--amend`/`rebase`d locally before the squash; `git grep` secret gate before push.
No `wip`, no "fix typo", no doc-only commit that does not solve the problem.

## AI integration (owner rule: OpenAI-compatible API, not a provider path)

`AI_BASE_URL` + `AI_MODEL` + `AI_API_KEY` (env only) · `POST {base}/chat/completions` with
`response_format: json_schema` · `AI_ENABLED=0` by default so a reviewer without a key is never blocked ·
`tools/ai_diff_review.py` produces the Conventional-Commits message **and** file:line findings from
`git diff --staged` / `main...dev` · `.githooks/pre-commit` runs it, `AI_ENABLED=0` or a timeout ⇒ "skipped",
never a blocked commit · `tests/test_llm.py` asserts the request shape and that the key never reaches a log.

## OpenAPI contract for the service API (replaces the old curl sweep)

| gate | tool | blocks |
|---|---|---|
| spec quality | **Spectral** `spectral:oas` + local rules (summary/description/tags/operationId/error schema) | merge |
| schema conformance | **Schemathesis** against the ASGI app | merge |
| breaking change | **oasdiff** vs the committed `docs/openapi.json` snapshot | merge |
| dead links | a job that fails if a URL in `README`/`docs` is absent from the spec | merge |

Every 2xx **and** every error uses a `response_model`; one `Problem` model reused for 4xx/5xx;
`docs/openapi.json` is regenerated and committed in the stage that changes the API, giving `oasdiff` a baseline.

## CI/CD

| trigger | jobs |
|---|---|
| PR / push to any branch | lint · pytest · **OpenAPI gates** (Spectral, Schemathesis, oasdiff) · `docker compose config` · `docker build` · secret scan · env parity |
| push to `dev` | everything above + **push image** `ghcr.io/lasttoss/b2-intrusion-events:sha-<short>` and `:dev` |
| tag `v*-dev` | push `:<tag>` + attach a build artifact (spec + test report) |
| tag `v*` on `main` | push `:vX.Y.Z` and `:latest` |
| CD | ends at a pullable tagged image + documented `make deploy IMAGE=ghcr.io/…`; there is no production host and the report says so instead of pretending |

Compose accepts a pulled image (`image: ${IMAGE:-b2-intrusion-events:dev}`), and `deploy/k8s` pins the ghcr
digest — so a reviewer can run Path A or Path C without ever building locally.

## Timeline

| clock | stage | gate |
|---|---|---|
| 11:25–11:35 | P0 skeleton (commit 1) | `make help` lists only real targets · every `.env` var present in `*.example` |
| 11:35–12:20 | P1 measure first (commit 2) | every number has a log + device block (Ryzen 7 8845HS, 22 GB, no discrete GPU) |
| 12:20–13:10 | P2 core logic (commit 3) | `pytest` green on geometry/tracker/zones/verify |
| 13:10–14:00 | P3 wiring (commit 4) | 4 channels decoding · one stored event with a snapshot · `docs/openapi.json` committed |
| 14:00–14:45 | P4 console (commit 5) | screenshot: 4 channels + event table + alert |
| 14:45–15:20 | P5 design doc (commit 6) | every decision has a reason and a rejected alternative |
| 15:20–16:05 | P6 ops + drill (commit 7) | drill log with detect → reconnect timestamps |
| 16:05–17:05 | P7 three paths (commit 8) | compose ✅ · bare metal ✅ · kind cluster: nodes Ready, deploys Available, one event stored in-cluster |
| 17:05–17:50 | P8 contract + CI/CD (commit 9) | Spectral 0 errors · Schemathesis green · oasdiff clean · image pushed to ghcr · `verify.sh` OK from a fresh clone |
| 17:50–18:35 | P9 documents (commit 10) | `pdfinfo` = 2 pages · retrospective 300–500 words · AI log ≥5 exchanges with tool+model+version |
| 18:35–19:20 | P10 KakaoWork webhook (commit 11) | K1/K3/K4/K5 green · K2 if a workspace URL exists (else mock receiver + honest note) |
| 19:20–19:55 | P11 publish | secret gate · zip fallback · `dev → main` · `v1.0.0` · repo loads in a private window |
| 19:55–20:20 | P12 review | 👤 owner reads README + report on a phone |
| 20:20–20:30 | P13 submit | 👤 email: link + report.pdf + demo + AI docs + sources |
| 01/12 07:00–08:00 | P14 resubmit | overnight fixes only, verify green, push, 👤 second email; 08:30 confirm final |

## README contract (one guide, not many)

`README.md` is the **only** install/run document:
1. What it is + one screenshot. 2. **Quick start, Path A — compose** (`cp .env.example .env` → `make data
DATA_ZIP=…` → `make up` → `make seed` → `http://localhost:8090`), each step with expected output.
3. **Verify** — `./scripts/verify.sh` and what each gate proves. 4. **Path B — bare metal** (venv, ffmpeg,
`deploy/systemd/*`). 5. **Path C — Kubernetes** (kind cluster, `deploy/k8s/`, what it proves, what kind is
not). 6. File map · ports · env table from `.env.example`. 7. Demo material + how to reproduce the numbers.

## Porting policy: eight defects of the reference build that must not reappear

1. `make data` → `scripts/fetch_data.sh` missing. 2. no `.dockerignore` (730 MB context).
3. `frame.jpg` 404 before the first frame. 4. `/asyncapi.yaml` documented but absent.
5. clip mp4 written with no `/clip` or `/evidence` route. 6. `models/*.onnx` gitignored.
7. two contract failures left unfixed (now impossible: the contract is generated and gated).
8. container gotchas already paid for once: `up -d` without `--profile` disables profiled services ·
publisher needs `restart: unless-stopped` · a failed `up` leaves `Networks={}` → DNS SERVFAIL (fix
`down --remove-orphans`) · mediamtx needs explicit `paths:` · Ultralytics overwrites one ONNX name for all
imgsz · `pkill -f` kills the calling shell (use `pkill -x`) · two SQLite writers lock at 03:00 ·
encode on the measured path costs 20.6 → 15.6 FPS.

## Slip rules (owner decides; agent reports at the checkpoint)

| checkpoint | if not green | action |
|---|---|---|
| 14:00 (core) | no event stored | stop adding features, fix the event path — the rest is decoration |
| 16:05 (ops) | drill not reproducible | ship the detection matrix with the numbers already measured; drop the `monitor` profile |
| 17:05 (3 paths) | kind fails or RAM runs out | compose + bare metal stay green; the k8s section states exactly what ran and what did not |
| 17:50 (contract/CI) | ghcr push blocked | keep the workflow, publish the image by hand later; report states the image tag and how to build it |
| 19:20 (KakaoWork) | no workspace URL | mock receiver + honest paragraph; the transport is still proven |
| 19:55 (publish) | repo unreachable | submit the zip tonight, push in the morning resubmission |
