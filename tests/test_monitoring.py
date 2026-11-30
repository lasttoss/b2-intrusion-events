"""Guards for the optional monitoring stack.

Three copies of the same thing exist on purpose — the compose overlay that is tested, the commented block in
compose.yaml that a reader uncomments, and the Helm chart that can only template files inside its own directory.
Duplication is fine as long as something fails when one of them drifts, which is what this file does. Nothing here
talks to Docker or a cluster: it is all file comparison.
"""

from __future__ import annotations

import json
import pathlib
import re

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "compose.yaml"
OVERLAY = ROOT / "deploy" / "monitor" / "compose.monitor.yaml"
ALERTS = ROOT / "deploy" / "monitor" / "alerts.yml"
DASHBOARD = ROOT / "deploy" / "monitor" / "grafana" / "dashboards" / "b2-overview.json"
CHART_FILES = ROOT / "deploy" / "helm" / "b2-intrusion-events" / "files"


def _commented_monitoring_block() -> dict:
    """The `# prometheus:` / `# grafana:` block in compose.yaml, uncommented and parsed."""
    lines = COMPOSE.read_text().splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip().startswith("# prometheus:"))
    block = []
    for line in lines[start:]:
        if line.startswith("  # ") or line.strip() in {"#", "  #"}:
            block.append(line[4:] if len(line) > 4 else "")
        elif line.strip() == "":
            block.append("")
        else:
            break
    document = "services:\n" + "\n".join(f"  {line}" if line else "" for line in block)
    return yaml.safe_load(document)["services"]


def _normalize(services: dict) -> dict:
    """Compare meaning, not formatting: stringify every scalar and drop ordering."""
    out = {}
    for name, spec in services.items():
        out[name] = {
            k: (sorted(v) if isinstance(v, list) else (str(v) if not isinstance(v, dict) else {kk: str(vv) for kk, vv in v.items()}))
            for k, v in spec.items()
        }
    return out


def test_commented_compose_block_matches_the_overlay_that_is_actually_run():
    commented = _normalize(_commented_monitoring_block())
    overlay = _normalize(yaml.safe_load(OVERLAY.read_text())["services"])
    assert set(commented) == {"prometheus", "grafana"}
    assert commented == overlay, (
        "the commented services in compose.yaml drifted from deploy/monitor/compose.monitor.yaml — "
        "uncommenting them would start something different from `make monitor`"
    )


def test_chart_copies_match_the_files_they_were_copied_from():
    assert (CHART_FILES / "alerts.yml").read_bytes() == ALERTS.read_bytes()
    assert (CHART_FILES / "b2-overview.json").read_bytes() == DASHBOARD.read_bytes()


def test_grafana_dashboard_only_queries_metrics_the_api_exports():
    """A panel on a metric nobody emits is an empty graph that looks like a broken system."""
    exported = set()
    for path in (ROOT / "app" / "b2").glob("*.py"):
        exported.update(re.findall(r"\bb2_[a-z0-9_]+", path.read_text()))
    dashboard = json.loads(DASHBOARD.read_text())
    queried = set()
    for panel in dashboard["panels"]:
        for target in panel["targets"]:
            queried.update(re.findall(r"\bb2_[a-z0-9_]+", target["expr"]))
    assert queried, "the dashboard queries no b2_ metric at all"
    assert queried <= exported, f"dashboard queries metrics the API does not export: {sorted(queried - exported)}"


def test_every_alert_rule_name_is_a_code_the_api_can_emit():
    names = set(re.findall(r"alert:\s*(ALERT_[A-Z0-9_]+)", ALERTS.read_text()))
    rules = len(re.findall(r"alert:\s*ALERT_[A-Z0-9_]+", ALERTS.read_text()))
    assert rules >= 10, "the ten rules the README and the runbook promise"
    emitted = set()
    for path in (ROOT / "app" / "b2").glob("*.py"):
        emitted.update(re.findall(r"\bALERT_[A-Z0-9_]+\b", path.read_text()))
    assert names <= emitted, f"rules for codes the API never emits: {sorted(names - emitted)}"
