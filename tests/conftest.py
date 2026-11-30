"""Order-independent baseline for every test module.

`b2.api` reads `DB_PATH`, `OUT_DIR`, `API_TOKEN` and friends at import time and calls `store.init()` as a
side effect of that import. A test that imports the module without an environment therefore writes to the
production `/out` — which is exactly what made `pytest tests/test_zones.py` fail when run on its own while
the full (alphabetical) suite passed only because an earlier module had already pinned a temp path.

Two things happen here:
  * a session-scoped env is installed *before the first test body* runs, so any import of `b2.*` that a test
    forgets to prepare still gets a throwaway database and output directory;
  * `fresh_modules()` is the shared way to drop cached `b2.*` modules, so a module-level fixture can re-import
    the app against its own `tmp_path` without resurrecting the leftovers of the previous test file.
"""
from __future__ import annotations

import os
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]

ENV_DEFAULTS = {
    "API_TOKEN": "",
    "SLO_WATCH_S": "3600",
    "WEB_DIR": str(ROOT / "app" / "web"),
}


@pytest.fixture(scope="session", autouse=True)
def _isolated_session_env(tmp_path_factory):
    """Never let an accidental `import b2.api` touch ./out. Restores the caller's environment afterwards."""
    tmp = tmp_path_factory.mktemp("session-env")
    values = {"DB_PATH": str(tmp / "session.db"), "OUT_DIR": str(tmp), **ENV_DEFAULTS}
    saved = {key: os.environ.get(key) for key in values}
    os.environ.update(values)
    if str(ROOT / "app") not in sys.path:
        sys.path.insert(0, str(ROOT / "app"))
    yield tmp
    for key, old in saved.items():
        if old is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = old


@pytest.fixture(scope="module")
def fresh_modules():
    """Purge every cached `b2.*` module so the next import re-reads the environment.

    The app caches its paths in module globals, so an isolated database per test module is only possible by
    importing it again. The old purge loops in the test files looked for `orb*` — the package was renamed to
    `b2` and those loops had been deleting nothing for a long time.
    """
    def purge() -> None:
        for name in [m for m in sys.modules if m == "b2" or m.startswith("b2.")]:
            del sys.modules[name]

    purge()
    yield purge
    purge()


@pytest.fixture(scope="module")
def api(tmp_path_factory, fresh_modules):
    """The FastAPI app on its own database, one instance per test module.

    `fresh_modules()` before the import is what makes the isolation real: `b2.api` caches `DB`, `OUT` and
    `API_TOKEN` in module globals at import time, so without a re-import a module would inherit the temp
    directory of whatever test file ran before it.
    """
    import importlib
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    tmp = tmp_path_factory.mktemp("api")
    os.environ.update({
        "DB_PATH": str(tmp / "api.db"),
        "OUT_DIR": str(tmp),
        "API_TOKEN": "",
        "WEB_DIR": str(ROOT / "app" / "web"),
    })
    fresh_modules()
    mod = importlib.import_module("b2.api")
    with TestClient(mod.app) as client:
        yield SimpleNamespace(mod=mod, client=client, tmp=tmp)
    fresh_modules()
