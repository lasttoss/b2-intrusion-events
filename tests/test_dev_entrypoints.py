"""Every command the first paragraph of the install path names must exist.

A dead `make` target in the README costs more than a missing feature: it is the first thing a reader runs, and
`make clean` was promised in two documents before it existed.
"""

from __future__ import annotations

import pathlib
import re
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _declared_targets() -> set[str]:
    text = (ROOT / "Makefile").read_text()
    return set(re.findall(r"^([a-z][a-z-]*):", text, re.M))


def test_every_target_the_documents_name_exists():
    declared = _declared_targets()
    for target in ("up", "down", "seed", "data", "models", "clean", "test", "lint", "verify",
                   "openapi", "report", "deploy"):
        assert target in declared, f"Makefile has no `{target}` target"
    # and the reverse direction: what the README tells a reader to type has to be real
    readme = (ROOT / "README.md").read_text()
    for target in sorted(set(re.findall(r"`make ([a-z][a-z-]*)", readme))):
        assert target in declared, f"README promises `make {target}`, the Makefile does not have it"


def test_preflight_creates_the_bind_mount_sources_and_is_idempotent():
    """`./out` is the bind-mount source for /out; running the preflight twice must change nothing."""
    script = ROOT / "scripts" / "preflight.sh"
    assert script.is_file()
    for _ in range(2):
        done = subprocess.run([str(script)], capture_output=True, text=True, cwd=ROOT)
        assert done.returncode == 0, done.stderr
    for rel in ("out", "out/live", "out/clips", "out/snap"):
        assert (ROOT / rel).is_dir(), f"preflight did not create {rel}"
    # the directory a clean clone gets from git, so a bare `docker compose up` also finds a source it can own
    assert (ROOT / "out" / ".gitkeep").is_file()
    ignore = (ROOT / ".gitignore").read_text()
    assert "!out/.gitkeep" in ignore

def test_preflight_survives_a_checkout_without_env(tmp_path):
    """A fresh clone has no .env (git-ignored) and no ./out -- `preflight` must still exit 0.

    This is the state a first-time reader is in: the fix for the readonly database is only useful if it runs before
    `.env` exists, which is exactly when the first `make up` happens.
    """
    (tmp_path / "scripts").mkdir()
    script = tmp_path / "scripts" / "preflight.sh"
    script.write_text((ROOT / "scripts" / "preflight.sh").read_text(encoding="utf-8"))
    script.chmod(0o755)

    done = subprocess.run([str(script)], capture_output=True, text=True, cwd=tmp_path)

    assert done.returncode == 0, done.stderr
    for name in ("out/live", "out/clips", "out/snap", "out/backups"):
        assert (tmp_path / name).is_dir(), f"{name} was not created"
