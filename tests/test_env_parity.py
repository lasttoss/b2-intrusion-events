"""Every documented knob exists, and every documentable file has an example twin.

The rule the project committed to: a `.env` file is never committed, but every variable the code reads
appears in `.env.example`. Without this test the example rots, and the next person's stack fails on a
missing variable that only the author knew about.
"""

from __future__ import annotations

import pathlib
import re
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / ".env.example"


def _vars_in(path: pathlib.Path) -> set[str]:
    keys = set()
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        keys.add(line.split("=", 1)[0].strip())
    return keys


def _compose_vars() -> set[str]:
    text = (ROOT / "compose.yaml").read_text()
    return set(re.findall(r"\$\{([A-Z0-9_]+)", text))


def test_example_matches_compose():
    missing = _compose_vars() - _vars_in(EXAMPLE)
    assert not missing, f"compose.yaml reads variables that .env.example never documents: {sorted(missing)}"


def test_example_covers_env_examples_in_deploy():
    documented = _vars_in(EXAMPLE)
    for twin in (ROOT / "deploy").rglob("*.env.example"):
        missing = _vars_in(twin) - documented
        assert not missing, f"{twin.relative_to(ROOT)} documents variables missing from .env.example: {sorted(missing)}"


def test_code_reads_only_documented_variables():
    """Anything getenv'd must be in the example, otherwise the default is a rumour."""
    documented = _vars_in(EXAMPLE)
    used: set[str] = set()
    for py in list((ROOT / "app").rglob("*.py")) + list((ROOT / "bench").rglob("*.py")):
        used |= set(re.findall(r"getenv\(\s*[\"']([A-Z0-9_]+)[\"']", py.read_text()))
    undocumented = used - documented
    assert not undocumented, f"code reads variables that .env.example does not document: {sorted(undocumented)}"


def test_deploy_examples_only_name_variables_the_code_reads():
    """The systemd examples are what an operator copies; naming a variable the code never reads is a trap.

    This caught `MODEL_FILE` in b2-worker.env.example while the worker actually reads `MODEL`: the example
    looked complete and the worker would have loaded the image's default model path instead.
    """
    used: set[str] = set()
    pattern = re.compile(r"(?:getenv|environ\.get|env\.get)\(\s*[\"']([A-Z0-9_]+)[\"']")
    for folder in ("app", "tools", "bench"):
        for py in (ROOT / folder).rglob("*.py"):
            used |= set(pattern.findall(py.read_text()))
    # variables that only make sense to compose/systemd itself
    # read by compose/systemd themselves, or consumed by the images rather than the python code
    external = {"API_BASE", "OUT_DIR", "PYTHON", "PATH", "IMAGE", "HOST_UID", "HOST_GID",
                "API_PORT", "RTSP_PORT", "DEMO_VIDEO", "DEMO_PATH"}
    for twin in (ROOT / "deploy").rglob("*.env.example"):
        unknown = _vars_in(twin) - used - external
        assert not unknown, f"{twin.relative_to(ROOT)} names variables no code reads: {sorted(unknown)}"


def test_no_real_env_file_is_tracked():
    tracked = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.splitlines()
    offenders = [
        f for f in tracked
        if (pathlib.PurePath(f).name.startswith(".env")) and not f.endswith(".example")
    ]
    assert not offenders, f"a real environment file is tracked: {offenders}"
