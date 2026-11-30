# SPEC — the vendor Exercise B2, exercise B2 (AI intrusion events)

Status: v2, for owner review · 2026-11-30 · deadline **2026-12-01 09:00 ICT** · submittable tonight, one
resubmission allowed the next morning.
Source of truth: the the vendor Notion page, full text in `docs/plans/notion-source-text.txt` (scratch file, not
part of the submitted repo).
Language of every artefact and every commit: **English**.

## 0. Work order — driven by the grading table, not by what is fun

| order | grading criterion | weight | build stage | version tag |
|---|---|---|---|---|
| 1 | **Completeness of the implementation** | **30%** | detection → zone → event → API → UI works end to end | `v0.1-core` |
| 2 | Understanding of the exercise | 15% | event semantics, RoI, dedup, WS — visible in the UI and in the report | `v0.2-ui` |
| 3 | **System structure and design decisions** | **20%** | `docs/architecture.md`: each decision + reason + rejected alternative | `v0.3-design` |
| 4 | Operations and scaling | 15% | activity log, alerts, metrics, one real fault drill, bottleneck order 8 → 80 → 10 000 | `v0.4-ops` |
| 5 | Code quality and reproducibility | 10% | clean clone → one command → green; three run paths (§3 D10); env parity | `v0.5-repro` |
| 6 | AI usage and self-verification | 10% | `docs/ai-usage-log.md` (tool + model + version, ≥5 exchanges), retrospective 300–500 words | `v0.6-ai` |
| 7 | Owner-requested extra (last, only after 1–6 are green) | — | KakaoTalk alert delivery (§4) | `v0.7-notify` |

A stage tag is created only when its gate is green; the tag message states the evidence (log file + number).

## 1. Functional requirements → acceptance criteria → verification

| id | Requirement (B2) | Acceptance criterion | Verify |
|---|---|---|---|
| R1 | Loop a supplied file as a local RTSP stream | `ffmpeg -re -stream_loop -1 -c copy` → `rtsp://rtsp:8554/cam1`, readable back | `ffprobe` line in `docs/logs/` |
| R2 | Camera registration API + RTSP address management | `POST/PATCH/GET/DELETE /api/cameras`; scheme validated; credentials never echoed | `pytest tests/test_api_contract.py` |
| R3 | Input is the registered RTSP stream, never a file | worker opens only DB URLs | `verify.sh` gate "a channel is decoding at N fps" |
| R4 | RoI setup (rectangle / polygon / config file / UI) | polygon drawn in the console **and** rectangle accepted by the API; both persisted | UI screenshot + `POST /api/zones` 422 test |
| R5 | Person/vehicle detection with a public pre-trained model | YOLOv8n ONNX, COCO classes 0,1,2,3,5,7 | report §"model and why" |
| R6 | Decide whether the object entered the RoI | anchor = bottom-centre of bbox; boundary policy documented | `tests/test_geometry.py`, `tests/test_zones.py` |
| R7 | Persist intrusion events, per camera | SQLite WAL, one writer (the API) | `.schema events` |
| R8 | Event list on the web UI | filters: camera, class, decision, time | screenshot |
| R9 | Web alert when an event occurs | banner + WebSocket push + row highlight | demo video |
| R10 | Event carries the 7 mandatory fields | §1.1 below | `tests/test_events.py::test_event_shape` |
| R11 | No duplicate event while the object stays inside | cooldown per (track, zone) + `enter_emitted` | `tests/test_zones.py::test_no_duplicate_enter` |
| R12 | Enter / Dwell / Exit are distinct | FSM with one event each, dwell threshold configurable | event stats distribution in the report |
| R13 | Real-time delivery (WS/SSE/webhook) | `WS /ws/events`; webhook transport exists | ws handshake gate |
| R14 | Snapshot saved for the event | annotated JPEG (zones + bbox + banner), atomic rename | `GET /api/events/{id}/snapshot` 200 |
| R15 | Evidence printable later | `GET /api/events/{id}/evidence` = event JSON + activity ±15 s + snapshot (+ clip) | `tests/test_evidence.py` |
| R16 | Measurements: inference FPS, latency, CPU, GPU, VRAM, memory | fresh, this host, raw logs | `docs/measurements.md` + `docs/logs/bench-*.log` |
| R17 | Report body ≤ 2 A4 pages | `pdfinfo` = 2 pages | `pdfinfo docs/report.pdf` |
| R18 | README: install, run, runtime env, file map, how to verify the demo | a stranger reaches green `./scripts/verify.sh` using the README alone | clean-clone dry run |
| R19 | Demo material | scripted video + screenshots + real logs | `docs/demo/`, `docs/screenshots/`, `docs/logs/` |

### 1.1 Event payload — mandatory (M) and bonus (B)

| field | M/B | type |
|---|---|---|
| `ts` (event time, ms, ICT) | M | int |
| `camera_id` | M | str |
| `type` (`intrusion`) | M | str |
| `object_class` (`person`/`car`/…) | M | str |
| `zone_id` | M | str |
| `confidence` | M | float |
| `frame_no` **and** `snapshot` path | M | int / str |
| `decision` (`enter`/`dwell`/`exit`) | B | str |
| `track_id` | B | int |
| `evidence.reasons[]` (verify stage) | B | list |

### 1.2 Report content — the eight items the page demands, and where they live

| # | Required report content | Section |
|---|---|---|
| 1 | How a local file becomes an RTSP stream | §RTSP loop |
| 2 | Camera registration API + RTSP address management | §API |
| 3 | RoI setup method | §RoI |
| 4 | Detection model and why it was chosen | §Model |
| 5 | Intrusion logic: centre vs bbox overlap vs boundary handling | §Decision logic |
| 6 | Duplicate suppression: debounce, dwell, re-entry | §Dedup |
| 7 | Event data structure | §Event schema |
| 8 | Measurements: inference FPS, latency, CPU, GPU, VRAM, memory | §Measurements |

## 2. Repo decisions

| id | Decision | Reason | Rejected |
|---|---|---|---|
| D1 | Single host, docker compose, one image, several `command`s | the vendor publishes "the appliance OS Runs Only on the vendor Server" — a dedicated on-prem box managed from a browser (the vendor's documentation) | k8s as the *default* — it solves a problem this deployment does not have |
| D2 | Commit `models/yolov8n_640.onnx` (13 MB) | reproducibility without torch/network | download-only, git-lfs |
| D3 | `scripts/fetch_data.sh` must exist and accept `--zip Video_BE.zip` | the reference repo's `make data` pointed at a missing script | manual unzip instructions |
| D4 | `.dockerignore` excludes `out/`, `.git/`, `*.onnx`, `docs/` | build context was 730 MB in the reference repo | none |
| D5 | Worker never writes SQLite | two writers ⇒ `database is locked` at 03:00 | shared writes |
| D6 | JPEG/mp4 encoding off the inference thread | measured 20.6 → 15.6 FPS on the measured path | inline encode |
| D7 | `frame.jpg` → **204 + UI overlay**, never a fake image | first frame takes ~2 s; 404 shows a broken image | 404 or placeholder |
| D8 | No URL in the README that the repo does not serve (e.g. `/asyncapi.yaml`) | a documented 404 is a contract failure | aspirational docs |
| D9 | **One README, one complete run guide**; no `INSTALL.md`, no per-path guides | owner rule: the reviewer runs it themselves; many guides = many places to fail | separate install docs |
| D10 | **Three run paths, all from that one README, all three actually validated on this host**: (A) docker compose — default and what the demo uses; (B) bare metal — venv + ffmpeg + systemd units; (C) Kubernetes — manifests in `deploy/k8s/`, applied to a real **kind** cluster on this machine | owner requirement: the machine is Linux, so all three can be validated (owner answer 2026-11-30). No path is claimed without a log | compose-only; "in theory" k8s |
| D11 | Every `.env*` ships with a committed `.env.example`; one test proves parity | owner rule; also catches a var that only exists on the author's machine | documenting vars in prose |
| D12 | One annotated tag per stage (`v0.1-core` … `v0.7-notify`), English message, evidence in the message | the grader reads commit history as the engineering narrative | one big commit at the end |
| D13 | Kubernetes path is validated for real: `kind` cluster (Docker-in-Docker node) → `kubectl apply -k deploy/k8s` → pods Running → one event stored by the in-cluster api; the log is committed | host has Docker 29.1.3, cgroup v2, 12 GB free RAM and reachable GitHub releases, so this is provable here; kind is a dev cluster, and the report says so | "manifests written, not run" |
| D14 | The exam text (`notion-source-text.txt`) lives **outside** the repo and is never committed | owner rule: the repo contains technical work only | keeping it in `docs/` |
| D16 | AI calls go through the **OpenAI-compatible** API only (`AI_BASE_URL/AI_MODEL/AI_API_KEY`), never a provider-specific path | owner rule 2026-11-30; also the only shape that keeps the code portable and testable with a mock server | vendor SDK, hardcoded endpoint |
| D15 | **Neutral naming**: repo `b2-intrusion-events`, no company name in the repo name, UI title, screenshots, images or file names. The company is credited once, in the report's first line ("submitted for Exercise B2, 2026.11") and in `docs/sources.md` for the task material | owner rule 2026-11-30: do not put their brand where it could look like endorsement or cause them trouble | repo/UI/images using the company name |

Honesty note for the report (D1 vs D10): the vendor publishes neither `docker` nor `kubernetes` in their pages;
the JD lists "Kubernetes or Docker Compose" as a *preferred* skill. So: compose is the default because the
product is a single dedicated server; k8s is shipped as the path for multi-node/multi-site, and the report
says exactly that.

## 3. Env discipline (owner rule, made checkable)

- Every env file has an example twin: `.env.example` (root, feeds compose) · `deploy/k8s/secret.example.yaml`
  · `deploy/systemd/*.env.example`. No file named `.env*` is ever committed; all `*.example` are.
- `tests/test_env_parity.py` greps every `${VAR}` in `compose.yaml`, every `os.getenv("…")` in `app/`, and
  every `Environment=` in the systemd units, then asserts each name appears in the matching `*.example`
  with a comment. A new variable without documentation fails CI.

## 4. Alert delivery to KakaoTalk — stage 7, after core is green

Reason it belongs: the product's AI Event product ends with push notification; in Korea that path is KakaoTalk.
It also feeds criterion 4 (operations). It is built **last** (owner decision) and must never delay stages 1–6.

### 4.1 Facts verified 2026-11-30 (sources: developers.kakao.com `/docs/ko/kakaotalk-message/rest-api`,
`/docs/ko/getting-started/quota`, `/docs/en/kakaologin/rest-api`; devtalk KOE322 FAQ)

| Fact | Value |
|---|---|
| Send-to-self | `POST https://kapi.kakao.com/v2/api/talk/memo/default/send`, `Authorization: Bearer`, form `template_object`, success `result_code: 0` |
| Scope | `talk_message`; **no app review** needed for send-to-self |
| Send-to-self is a memo | **no push sound** (Kakao staff answer, devtalk 139246) |
| Send-to-friends | `/v1/api/talk/friends/message/default/send`, `receiver_uuids` ≤ 5, **requires 사용 권한 review** |
| AlimTalk | business channel + template approval + cost per message → out of scope |
| Daily quota | 30 000/app · 100/sender · 100/receiver · **20 per sender-receiver pair** |
| Refresh token | 2-month life; refreshing when the token is ≥1 month old **rotates** it; expired ⇒ `KOE322` |

### 4.2 Design

1. `app/b2/notify.py`, one interface `Notifier.send(payload) -> Delivery`, transports: `log` (default,
   writes `out/notify/<id>.json`), **`kakao_work_webhook` (the owner's choice: KakaoWork Incoming Webhook,
   Block-Kit `text` + `blocks`)**, `webhook` (any relay, e.g. a self-hosted KakaoTalk bridge).
   `kakao_memo` (send-to-self) is documented as the zero-approval alternative but is **not** the demo path:
   owner decision 2026-11-30 — use the webhook.
   When no workspace URL exists, `scripts/mock-kakaowork.py` (stdlib, prints + validates the received
   JSON) stands in for the room so K3/K4 can still be proven, and the report says which one was used.
2. Outbox table; delivery never blocks event insert.
3. Coalescing per `(camera, zone, class)` in 60 s + quota guard against the 20/pair/day window.
4. Retry 5 s → 15 m, 6 attempts, `dead` ⇒ activity `NOTIFY_DEAD`.
5. Token refresh at 80 % of `expires_in` or on 401; **rotated refresh token persisted** to
   `out/state/kakao_token.json`; `KOE322` ⇒ `NOTIFY_TOKEN_INVALID` + fall back to `log`, never crash.
6. Message: camera name, zone, class, confidence, local time, snapshot URL, event id. No RTSP URL, no PII.

### 4.3 Acceptance

K1 reviewer without credentials gets green (`log` transport) · K2 a real KakaoWork room receives an event
(`make notify-test`, HTTP 200 from the webhook in a log) — or, if no workspace URL is available, the mock
receiver proves the same transport and the report states it plainly · K3 30 events in 60 s ⇒ 1 message with
a counter · K4 a broken/rotated URL ⇒ retry, then `NOTIFY_DEAD`, events unaffected · K5 secrets never in the
payload, never in git.

## 3bis. Two different "standard" things — do not mix them up

| # | What | Standard used here | NOT used |
|---|---|---|---|
| A | The **HTTP API of this service** | **OpenAPI 3.1** document generated by FastAPI, gated by Spectral + Schemathesis + oasdiff (§3bis.1) | a bash `curl` sweep of 36 hand-picked calls |
| B | The **AI integration** (AI reads the staged diff at commit time, and the optional verify stage) | **OpenAI-compatible API**: `POST {AI_BASE_URL}/chat/completions` with `model`, `messages`, JSON-schema `response_format` (§3bis.2) | a provider-specific endpoint such as `api.<provider>/chat` |

### 3bis.1 REST contract = the generated OpenAPI document

| Gate | Tool | Proves |
|---|---|---|
| Spec quality | **Spectral** (`spectral:oas` + local rules) | every operation has `summary`, `description`, `tags`, a stable `operationId`, and an error response with a schema |
| Schema conformance | **Schemathesis** against the ASGI app | real requests/responses obey the published schema, including 422 shapes |
| Breaking change | **oasdiff** against the committed snapshot `docs/openapi.json` | no endpoint/field/status disappears silently between stages |
| Dead link | CI job | no URL in `README`/`docs` that the service does not serve (kills the `/asyncapi.yaml` class of bug) |

### 3bis.2 AI integration = the OpenAI standard, provider-agnostic

One client, one wiring, no vendor lock:

```
AI_BASE_URL=https://api.openai.com/v1     # any OpenAI-compatible gateway works
AI_MODEL=gpt-4.1-mini                     # named, never hardcoded in code
AI_API_KEY=<from env only>                # never in git, never logged
AI_ENABLED=0                              # default OFF: the reviewer needs no key
```

- Request shape: `POST {AI_BASE_URL}/chat/completions`, body `{model, messages, temperature, response_format}`,
  `response_format = {"type":"json_schema","json_schema":{...}}` so the answer is machine-checkable.
- `app/b2/llm.py`: ~80 lines, httpx, 20 s timeout, 2 retries with backoff, cost/latency logged, **the key is
  never put in a log line or an error message**.
- `tools/ai_diff_review.py` — the owner's use case: it reads `git diff --staged` (or `main...dev` before a
  release), asks the model for (a) a Conventional-Commits message, (b) findings with `file:line` + severity,
  then prints them. Wired as `.githooks/pre-commit` and an **advisory** PR job. Hard rules: `AI_ENABLED=0` or
  no key ⇒ it prints "AI review skipped" and never blocks; a Blocker finding blocks only with `--strict`;
  a timeout never blocks a commit; the diff is truncated to a token budget and secrets are redacted before
  sending.
- `tests/test_llm.py` mocks the endpoint and asserts the request shape (path, `model`, `messages`,
  `response_format`), the timeout path, and that no key appears in logs or exceptions.
- The in-app verify stage stays deterministic rule-based by default (`VERIFY_VLM=off`); the VLM-verify idea is
  documented as the next step with its cost and the condition under which it would be measured — never
  claimed as done.

## 3ter. Branches, CI and image registry (owner requirement)

| thing | decision |
|---|---|
| branches | `main` = released state only · `dev` = integration · `feat/*`, `test/*`, `docs/*`, `chore/*` = one per stage, short-lived |
| merge standard | feature → `dev` **squash merge** (one commit per stage ⇒ the 11-commit history in the plan is exactly what the reviewer sees) · `dev` → `main` **fast-forward only** |
| gates before merge | CI green (lint, tests, OpenAPI gates, compose config, image build) + stage gate (`scripts/verify.sh`) |
| versions | `v0.1.0-dev` … `v0.7.0-dev` annotated on `dev` · `v1.0.0` on `main` at submission |
| image | `ghcr.io/lasttoss/b2-intrusion-events`, tags `:sha-<short>`, `:dev`, `:vX.Y.Z-dev`; CI pushes with `GITHUB_TOKEN` (`packages: write`) |
| image in the paths | compose uses `image: ${IMAGE:-b2-intrusion-events:dev}` so a reviewer can `IMAGE=ghcr.io/… docker compose up` without building; `deploy/k8s` pins the ghcr digest |
| CD | stops at a **pullable, tagged image** + `make deploy IMAGE=…`; there is no production host, and the report says exactly that instead of pretending |
| local-first | the repo is created late, so branches are merged locally with `--squash`; the identical rule (PR + green checks + squash) applies from the first push |

## 4bis. Commit discipline (owner rule: history is read, so no noise)

Eleven commits for the whole project, one per meaningful unit of technical work, each one building and
passing tests, each one carrying its own evidence. No `wip`, no "fix typo", no formatting-only commit, no
commit for a document that does not solve the problem. Scratch work stays local (`--amend`/`rebase`) until
it is worth publishing. The exact list is `docs/plans/plan-1day.md` §Commit plan.

| rule | meaning |
|---|---|
| one commit = one idea | the diff answers "what did this engineer decide here?" |
| claim + proof together | a measured number and the log that produced it never sit in different commits |
| no secrets ever | `git grep` secret gate runs before push, and the history is scanned |
| tags are milestones | `v0.1-core` … `v0.7-notify`, annotated, English, evidence in the message |

### Kubernetes acceptance (Path C)

| id | Criterion | Verify |
|---|---|---|
| C1 | Cluster comes up on this host | `kind create cluster --name b2` ⇒ `kubectl get nodes` Ready, log committed |
| C2 | All workloads run in-cluster | `kubectl -n b2 get deploy,cronjob` all Available; log committed |
| C3 | The pipeline works inside the cluster | one intrusion event stored by the in-cluster api + one snapshot on the PVC (`kubectl exec` + `curl`) |
| C4 | Env comes from ConfigMap + Secret | `kubectl -n b2 describe deploy api` shows `configMapKeyRef`/`secretKeyRef`, no plaintext secret in git |
| C5 | Limits and probes are set | `resources.limits` and `readinessProbe` present on api/worker; the OOM story has a k8s counterpart |
| C6 | Honest limits written down | report states: kind is a single-node dev cluster, SQLite on RWO forces `replicas: 1` for api; scaling out means Postgres + sharded workers |

## 5. Non-goals

GPU inference (no discrete GPU here) · WebRTC/HLS (MJPEG is enough) · Kubernetes *cluster operations* beyond
shipping manifests · AlimTalk · face recognition.

## 6. Open questions

| id | Question | Blocks |
|---|---|---|
| Q-A | **answered: `kakao_work_webhook`** (owner, 2026-11-30) | — |
| Q-B | Does a KakaoWork workspace + Incoming Webhook URL exist? If not, the mock receiver proves the transport and the report says so. | v0.7 / K2 |
| Q-C | **answered: `github.com/lasttoss`, repo `b2-intrusion-events` (public, empty)**; verified 2026-11-30 that `~/.ssh/id_ed25519_lasttoss` is already authorised (`Hi lasttoss! You've successfully authenticated`) ⇒ **push needs no token**. Only two things remain: (1) create the empty public repo (browser, owner — or a token file for `gh`), | publish |
| Q-D | Commit the 13 MB ONNX into the public repo? (recommended: yes) | core stage |
| Q-E | Demo video: needs a real person walking into the RoI, or is a supplied clip enough? | demo |
| Q-F | **answered: never committed** — the file now lives in `~/projects/dungtt/_exam-ref/` (D14) | — |
