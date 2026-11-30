# Sources

Every URL was read on **2026-11-30** unless stated otherwise. Anything not listed here is my own measurement,
committed under `docs/logs/`.

## Deployment context

The design assumes a dedicated on-premise server managed from a browser rather than a cluster; that assumption
comes from the exercise brief and from what any appliance-style CCTV product documents, not from a public URL
worth citing.

## Model and inference

1. Ultralytics, *YOLOv8 documentation* — model sizes, COCO classes, export to ONNX.
   <https://docs.ultralytics.com/models/yolov8/> · accessed 2026-11-30.
2. Ultralytics, *Export mode* — `imgsz`, `simplify`, and the reason one export overwrites the previous file name.
   <https://docs.ultralytics.com/modes/export/> · accessed 2026-11-30.
3. ONNX Runtime, *Python API and performance tuning* (`intra_op_num_threads`, CPU execution provider).
   <https://onnxruntime.ai/docs/performance/tune-performance/> · accessed 2026-11-30.

## Streaming and containers

4. mediamtx (formerly rtsp-simple-server), *configuration* — `paths:` must be declared for a publisher to be
   accepted. <https://github.com/bluenviron/mediamtx> · accessed 2026-11-30.
5. FFmpeg, *rtsp muxer and `-rtsp_transport`* — TCP transport and why H264 in RTP wants 32-aligned widths.
   <https://ffmpeg.org/ffmpeg-protocols.html#rtsp> · accessed 2026-11-30.
6. Docker, *Compose file reference — profiles and interpolation*; and *`--remove-orphans`*.
   <https://docs.docker.com/compose/profiles/> · accessed 2026-11-30.
7. Kubernetes, *Persistent Volumes — access modes* (why `ReadWriteOnce` is the honest choice for SQLite).
   <https://kubernetes.io/docs/concepts/storage/persistent-volumes/#access-modes> · accessed 2026-11-30.
8. kind, *Configuration* (`extraPortMappings`, `kind load docker-image`). <https://kind.sigs.k8s.io/docs/user/configuration/> · accessed 2026-11-30.

## API and contract testing

9. FastAPI, *Extending OpenAPI* and *Additional responses in OpenAPI* — why 404 has to be declared by hand.
    <https://fastapi.tiangolo.com/advanced/additional-responses/> · accessed 2026-11-30.
10. Schemathesis, *Checks reference* (ST101 server error, ST103 undocumented status, ST202 schema-valid request
    rejected). <https://schemathesis.readthedocs.io/en/stable/checks.html> · accessed 2026-11-30.
11. Stoplight Spectral, *Rulesets and the `oas` ruleset*. <https://docs.stoplight.io/docs/spectral/> · accessed 2026-11-30.
12. SQLite, *Write-ahead logging* and the `.backup` API. <https://www.sqlite.org/wal.html> · accessed 2026-11-30.

## Alerts

13. Kakao, *Kakao Work incoming webhook*. <https://developers.kakao.com/docs/latest/en/kakaowork/common> ·
    accessed 2026-11-30.
14. Kakao, *KakaoTalk message API — memo default send* (`talk_message` scope; the transport that is documented
    here and deliberately not implemented, because its user token rotates every two months).
    <https://developers.kakao.com/docs/latest/en/kakaotalk-message/common> · accessed 2026-11-30.
15. Kakao, *Quotas* — 20 messages per sender/receiver pair per day, which is where `NOTIFY_MAX_PER_DAY=20` comes from.
    <https://developers.kakao.com/docs/latest/en/kakaotalk-message/rest-api#quotas> · accessed 2026-11-30.

## Practice

16. Google, *Code review developer guide* — the severity scale used in reviews here (Blocker/Critical/Major/Minor).
    <https://google.github.io/eng-practices/review/> · accessed 2026-11-30.
17. Conventional Commits 1.0.0 — the commit format used throughout.
    <https://www.conventionalcommits.org/en/v1.0.0/> · accessed 2026-11-30.
