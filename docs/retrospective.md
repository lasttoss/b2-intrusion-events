# Retrospective

I had one day, so the plan was built backwards from the grading table: core pipeline, then the understanding
that is graded on top of it, then design, ops, reproducibility, and the alert channel last because it is a
delivery mechanism and not the product. That order held, with one exception — the console got an hour more than
planned because an event you cannot inspect is not evidence.

Three things worked. First, **measure before believing**: every claim in the report points at a log file that
was produced by a command. That habit caught the bug I am most embarrassed by, `every_n`: a script under test
for "CPU is too high" coolly, documented as the single knob for trading latency against CPU, which no code path
ever read. The worker was running the detector on every frame of every channel and had been from the first
commit. Two lines fixed it; a week of capacity planning would not have. Second, **fuzz the contract, do not
review it**: I had already reviewed my own API, and Schemathesis found six defects in fifteen seconds, four of
them 500s that any client with a token could trigger. Third, **drills over prose**: stopping a publisher and
watching `CHANNEL_LOST → five retries → CHANNEL_CONNECTED` produces a runbook someone can follow, because it is
the transcript of what actually happened.

Three things did not work. The reference repository's half-finished features (a clip written with no route to
serve it) were a trap, and I only escaped it by rebuilding in a fresh repository and re-deriving every number.
Kubernetes cost more than it should have: three separate path mistakes that all came from writing manifests from
memory instead of from the Dockerfile. And the day's biggest time sink was not engineering but environment
archaeology — a reference stack eating 14 cores, so that the first benchmark measured the neighbour, not the
product. That lesson is now written into `docs/measurements.md`: a number without its load context is a rumour.

With another day I would fix the architecture's one real compromise before adding anything: SQLite behind two
API replicas is fine to read and fights to write, so the store moves to Postgres with snapshots in object
storage; then worker sharding becomes possible and the "one worker replica" note in `deploy/k8s/worker.yaml`
turns into a Deployment that can actually scale. After that: a second camera vendor's quirks in the publisher
(reconnect, odd resolution, missing audio), and a night of fuzzing with real network faults instead of the two
drills I had time for.

What I would tell the next person: build the smallest thing that produces one real event with its evidence, get
that on screen, and only then write the documents. The documents were the part that stayed honest precisely
because the thing underneath them was already running.
