# B2 — AI intrusion event system (RTSP → detection → zone events → web console)

Submitted for **Exercise B2 (2026.11)**, exercise **B2**.

A camera stream comes in over RTSP, a YOLOv8n detector finds people and vehicles, a tracker keeps
identity across frames, a polygon region of interest turns movement into `enter` / `dwell` / `exit`
events, and the event — with its annotated snapshot — is stored and pushed to a web console.

**The full install, run and verification guide is written with the release** (`v1.0.0`), because it must be
verified end to end against the commit it documents. Until then this file deliberately stays short: a guide
that has not been run against the code is a guess, not documentation.

Work in progress stages: `v0.1.0-dev` core → `v0.7.0-dev` alert delivery → `v1.0.0` submission.
