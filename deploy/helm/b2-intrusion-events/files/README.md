Files copied verbatim into ConfigMaps by `templates/monitoring.yaml`.

`alerts.yml` and `b2-overview.json` are the same files the compose stack mounts from `deploy/monitor/`,
duplicated here because a Helm chart can only template files inside its own directory. They are kept in step by
`tests/test_monitoring.py`, which fails if any copy drifts from its original.
