"""The generated OpenAPI document is the contract, so a test keeps it honest.

Three failure modes are worth catching without a browser or a live stack:
a document that no longer matches the code (drift), a document that is not valid OpenAPI, and a route
that exists in the app but never made it into the document.
"""

from __future__ import annotations

import importlib
import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "openapi.json"


@pytest.fixture(scope="module")
def api_module(tmp_path_factory):
    """Import the app once, pointed at a throwaway database so nothing touches ./out."""
    tmp = tmp_path_factory.mktemp("openapi")
    for key, value in {
        "DB_PATH": str(tmp / "contract.db"),
        "OUT_DIR": str(tmp),
        "API_TOKEN": "",
        "SLO_WATCH_S": "3600",
        "WEB_DIR": str(ROOT / "app" / "web"),
    }.items():
        import os

        os.environ[key] = value
    sys.path.insert(0, str(ROOT / "app"))
    for mod in list(sys.modules):
        if mod == "orb" or mod.startswith("orb."):
            del sys.modules[mod]
    return importlib.import_module("b2.api")


def test_committed_document_is_valid(api_module):
    from openapi_spec_validator import validate

    validate(json.loads(DOC.read_text()))


def test_committed_document_matches_the_code(api_module):
    """Drift kills the document's value: whoever codes against it needs it to be today's truth."""
    live = json.loads(json.dumps(api_module.app.openapi(), sort_keys=True))
    committed = json.loads(DOC.read_text())
    assert live == committed, (
        "docs/openapi.json is stale: run `make openapi` (or scripts/openapi.sh) and commit the result"
    )


def test_every_route_is_documented(api_module):
    documented = json.loads(DOC.read_text())["paths"]
    documented_routes = {
        (method.upper(), path)
        for path, item in documented.items()
        for method in item
        if method in {"get", "post", "patch", "put", "delete"}
    }
    live_routes = set()
    for route in api_module.app.routes:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None)
        if not path or not methods or not getattr(route, "include_in_schema", False):
            continue
        for method in methods:
            if method in {"GET", "POST", "PATCH", "PUT", "DELETE"}:
                live_routes.add((method, path))
    assert live_routes == documented_routes, (
        f"undocumented: {sorted(live_routes - documented_routes)}; "
        f"documented but gone: {sorted(documented_routes - live_routes)}"
    )


def test_every_operation_explains_itself(api_module):
    """Same rule the Spectral lint enforces, so the failure shows up in pytest too."""
    doc = json.loads(DOC.read_text())
    silent = [
        f"{method.upper()} {path}"
        for path, item in doc["paths"].items()
        for method, op in item.items()
        if method in {"get", "post", "patch", "put", "delete"} and not op.get("description")
    ]
    assert not silent, f"operations with no description: {silent}"
