# AI usage log

Tooling: **pi** (CLI coding agent, v0.82.1 as reported by `pi --version` on 2026-11-30) with model **DeepSeek V4.1 Flash** (`deepseek-v4.1-flash`), routed by
the `model-router` extension between two providers of the same weights (`commandcode`, `ollama-cloud`). Tools the
agent used: `bash`, `read`, `grep`, `edit`, `playwright` (screenshots), `docker`, `gh`, `ai-memory` (project
knowledge base). Every claim below was checked against a command's output, not accepted from the model.

The repository was built in one day, prompt by prompt. What follows is the log that matters: the seven exchanges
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

**6 · Helm chart: lint was green, the cluster was not (23:00)**

> *Prompt (translated):* "the k8s part — I want a Helm chart" — turn `deploy/k8s/` into a chart. The owner wrote
> in Vietnamese; every artefact in this repository is English, so prompts are translated and the paraphrase kept
> faithful rather than polished.

The chart itself was the easy part: 14 templates, `helm lint` clean, `helm template` rendering ten objects and
fourteen with every option on. Then the install crash-looped, twice, and both failures were invisible to lint
because lint only reads YAML:

1. **The image tag pointed at a pre-rename image.** `b2-intrusion-events:k8s` still had `/srv/orb`, so every
   container died with `No module named 'b2'`. The fix was `kind load docker-image …:dev` and `image.tag=dev` —
   but the diagnosis only worked because the log line named the module, not the manifest.
2. **`python3 -m b2.maintenance --once` had never been a valid command.** One pass is the default; `--once`
   exits 2. The same broken string was in `deploy/k8s/maintenance.yaml`, `docs/ops-runbook.md` and
   `docs/incident-response.md`, i.e. the retention CronJob failed at every tick *and* the runbook command a human
   would type during a disk incident failed too. Two tests now pin both directions: no flags runs one pass,
   `--once` still exits non-zero.

And one that only showed up on the second install: a chart-created PVC is deleted by `helm uninstall`, taking the
database, snapshots and clips with it, and a reinstall inside the grace period then schedules against a claim that
is still terminating. Now annotated `helm.sh/resource-policy: keep`, verified by uninstalling and watching the
claim stay `Bound` while the pods came back `1/1 Running` and `/healthz` answered 200
(`docs/logs/path-c-helm-20261130.log`).

Third, in the same family and only visible with `kubectl exec`: Grafana came up `1/1 Running`, reported
`/api/health ok`, and provisioned **nothing** — a ConfigMap volume is a flat directory, so
`/etc/grafana/provisioning` received `datasource.yml` instead of `datasources/prometheus.yml`. Two ConfigMaps with
explicit `items` paths fixed it, and the check is `/api/datasources` returning the Prometheus entry, not the pod
being green.

Then `promtool` did to the alert rules what `helm install` did to the chart: it failed a rule that looked fine.
`ALERT_OOM_KILL`'s description contained `` `docker inspect -f '{{.State.OOMKilled}}'` `` — Prometheus expands
`{{…}}` in annotations as a Go template, so the annotation shipped to any receiver would have read
`<error expanding template>`. Nothing about the rule *firing* was wrong; the advice next to it was garbage, which
is exactly the part no linter reads. The rule file now carries a comment about the braces, and the promtool case
compares annotations verbatim so it cannot come back. (`make test-alerts`; also wired into `scripts/verify.sh`.)

Looking at the new panel rather than at the test output found the last one, and it was the worst of the night:
"Worker memory" climbed to 100 % and `ALERT_MEMORY_PRESSURE` sat at **critical** on a perfectly healthy worker.
`memory.current` counts page cache, and the model file plus clip reads had ~750 MB of it cached inside a 1500 MB
limit — reclaimable memory the kernel takes back before it kills anything. Every number was measured, the
comparison was wrong. `meminfo.memory_state()` now reports the working set (`current - inactive_file`), keeps
`current_mb`/`cache_mb`/`anon_mb` for whoever needs the breakdown, and the alert dropped to 41 % with
`/api/alerts` empty. The regression test states both numbers so the naive fix cannot come back.

One more environment failure worth noting because it looked like a code failure: `scripts/verify.sh` failed at the
Schemathesis gate with `required file not found`. The cause was a console script whose shebang still pointed at a
venv path that no longer exists — the script was fine, the invocation was not. It now goes through the interpreter
(`from schemathesis.cli import schemathesis`) instead of the shebang-carrying wrapper.

Asked "if it OOMs, does Kakao get the reason?", the honest answer was **no, and neither did any other alert**.
Only intrusion events were written to the outbox; `ALERT_OOM_KILL` lived in `/api/alerts`, the console banner and
Prometheus, so the one page a person actually reads stayed silent. Six lines of wiring later the watcher enqueues
one row per code inside the existing renotify window, and `notify.render()` grew an alert branch that prints the
severity, the message and every scalar from the rule's context, plus the playbook step.

The first live run still got it wrong in a way only a running system shows: the notifier container was still the
old image, so the alert row rendered through the event branch and arrived as
`Intrusion detected: None · alert · confidence 0.00`. A test now asserts `kind: alert` in the row and the Kakao
text block containing the cause.

The pattern from §5 repeated again: **the templates passed every check that did not require a cluster.** What
caught it was `helm install --wait` failing, `kubectl logs` naming a module, and a `create job --from=cronjob` that
returned `unrecognized arguments`.

**7 · The same bug twice, and why the second fix was a rule (00:40)**

CI had been failing on and off all night, and one red run at 00:20 was a contract violation I had already "fixed":
`POST /api/cameras` answered 200 to `target_fps: true`, exactly the shape of the heartbeat bug fixed an hour
earlier. The model's instinct — mine too — was to fix the field. Fixing the field fixes one field: pydantic's lax
mode coerces `true` into 1 and `"5"` into 5 for *every* numeric input, so the next endpoint would have had the
same hole and the next fuzzer run would have found it.

So the fix became a rule instead: one `_Strict` base with `ConfigDict(strict=True)`, parent of every request
model. Three consecutive local Schemathesis runs and the CI contract job on `dev` and `main` are the check.

The same review pass found that the report **understated** twice — it listed Helm as "not built" and claimed CI
"has never run on GitHub" when the repository had 72 runs, 60 green and 12 red. Both were corrected, which is the
uncomfortable lesson: a document is as likely to be wrong in the modest direction, and it costs the same. Then it
happened a third time inside the fix itself: the replacement §10 item claimed the OOM drill had never been run,
while `docs/logs/drill-oom-1142.log` had `OOMKilled=true exit=137` and a critical `ALERT_OOM_KILL` from that very
morning — the drill had been run, by me, before the sentence was written. The correction is now the last proof gap
that is actually still open: no real Kakao Work workspace has received a message.

**8 · What the model was good at (all day)**

Boilerplate with a real structure: the FastAPI surface, the activity/alerts ledger, the retention pass, the 176-test suite,
the runbook and incident-response documents, and prose that stayed consistent with the logs it was given. The
division of labour that held up: **the model writes, the shell decides.** Every number in the report comes from a
committed log, and every one of the bugs above was found by running something, not by asking the model to
check its own work.
