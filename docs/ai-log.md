# AI usage log

Tooling: **pi** (CLI coding agent, v0.82.1 as reported by `pi --version` on 2026-11-30) with model **DeepSeek V4.1 Flash** (`deepseek-v4.1-flash`), routed by
the `model-router` extension between two providers of the same weights (`commandcode`, `ollama-cloud`). Tools the
agent used: `bash`, `read`, `grep`, `edit`, `playwright` (screenshots), `docker`, `gh`, `ai-memory` (project
knowledge base). Every claim below was checked against a command's output, not accepted from the model.

The repository was built in one day, prompt by prompt. What follows is the log that matters: the six exchanges
where the model's first answer was wrong or incomplete and the measurement caught it.

---

**1 · Scaffolding and the first real bug (10:20)**

> *Prompt:* "Set up the project skeleton, the detector module and a throughput benchmark. Do not port anything
> blindly — the reference build has known defects."

The model produced the package layout, a pinned `requirements.txt`, the AI diff-review tool and a bench harness
in one pass. It also wrote a detector module that passed a hand-run test. **What it got wrong:** `SnapshotWriter.run()`
unpacked a two-tuple from a three-element queue item, which raised `NameError` inside a thread — the process
stayed up and simply stopped writing snapshots. Caught by reading the container log, not by the tests.
Fix: unpack three fields, and a test that asserts the writer thread is alive.

**2 · The knob that did nothing (17:15)**

> *Prompt:* "Everything is running but the worker is eating 14 cores for four channels. Find out why."

First hypothesis from the model: clip encoding on the hot path, then FFmpeg decoder thread pools. Both were
tested and both were wrong — `CLIP_SECONDS=0` changed memory by 152 MB and CPU by nothing; pinning
`OPENCV_FFMPEG_CAPTURE_OPTIONS=threads;2` changed CPU by nothing. The third pass found it: `every_n` was stored,
reported in the activity log and documented as *the* tuning knob, and never applied to the inference decision, so
the detector ran on every frame of every channel. **The model had written that bug itself two commits earlier and
had described the knob in the architecture document as working.** The measurement is what disagreed:
14.87 → 10.97 cores after a two-line gate (`docs/logs/every_n-experiment-*.log`).

**3 · Contract fuzzing over self-review (18:30)**

> *Prompt:* "The API contract must be the generated OpenAPI document, not a curl sweep. Add Spectral,
> Schemathesis and a drift test."

The model's first pass produced a document that linted clean *because the rules were too weak*. Tightening the
ruleset (every operation tagged and explained) and running Schemathesis found six real defects the model had
missed in review: nine by-id routes returning 404 without documenting it, two untagged operations, and four
500s — malformed base64 snapshot, `track_id = 2**63` overflowing SQLite's INTEGER, a path-shaped event id
reaching pathlib (`ENAMETOOLONG`), and an undocumented 204. Each became a test. **Useful lesson for the log:** the
model reviewing its own code found none of these; a fuzzer found all six in 15 seconds.

**4 · Zone coordinates (21:45)**

> *Prompt:* "The bare-metal run has a camera and a zone but no events. Diagnose."

The model first blamed CPU contention and `infer_ms=127`. The actual cause: it had written the zone with pixel
coordinates (`[[300,420],…]`) while the engine expects **normalized** 0..1 points — and its own OpenAPI docstring
said "pixel coordinates", so the documentation and the code disagreed. Fixed the polygon, then fixed the model
schema (`field_validator` bounds 0..1) and the docstring. Events appeared within a minute.
**Pattern:** the model knew the convention in one file and contradicted it in another.

**5 · Kubernetes manifests that only looked right (22:15)**

> *Prompt:* "Validate the k8s path for real on kind, not just apply the YAML."

The manifests applied and the pods crash-looped. Three model errors surfaced at once: `--app-dir /app` when the
image's workdir is `/srv`; publishers pointed at `/data` while the manifest mounted `/media`; and the image had
never contained the model, because `.dockerignore` excluded `models/`. All three are the same class of mistake —
a path written from memory instead of from the file that defines it. After the fix: six pods `Running`, nodePort
answering 200, events through the PVC (`docs/logs/path-c-kubernetes-*.log`).

**6 · What the model was good at (all day)**

Boilerplate with a real structure: the FastAPI surface, the activity/alerts ledger, the retention pass, the 162-test suite,
the runbook and incident-response documents, and prose that stayed consistent with the logs it was given. The
division of labour that held up: **the model writes, the shell decides.** Every number in the report comes from a
committed log, and every one of the six bugs above was found by running something, not by asking the model to
check its own work.
