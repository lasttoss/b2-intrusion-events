"""The diff-review tool redacts credentials and never blocks on an outage."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import ai_diff_review as tool  # noqa: E402


def test_redacts_credentials_before_the_diff_leaves_the_machine():
    diff = (
        '+API_KEY = "sk-proj-abcdefghijklmnopqrstuvwxyz123456"\n'
        '+curl -H "Authorization: Bearer abcdef123456"\n'
        '+url = "rtsp://admin:secretpw@10.0.0.5:554/Streaming/Channels/101"\n'
    )
    clean, hits = tool.redact(diff)
    assert hits >= 3
    assert "sk-proj-abcdefghijklmnopqrstuvwxyz123456" not in clean
    assert "Bearer abcdef123456" not in clean
    assert "admin:secretpw@" not in clean
    assert "<redacted>" in clean


def test_skips_cleanly_when_ai_is_disabled(monkeypatch, capsys):
    monkeypatch.delenv("AI_ENABLED", raising=False)
    monkeypatch.delenv("AI_API_KEY", raising=False)
    assert tool.main(["--staged"]) == 0
    assert "skipped" in capsys.readouterr().out.lower()


def test_a_transport_failure_is_skipped_not_fatal(monkeypatch, capsys):
    monkeypatch.setenv("AI_ENABLED", "1")
    monkeypatch.setenv("AI_API_KEY", "sk-test-abcdefghijklmnopqrstuvwxyz")
    monkeypatch.setenv("AI_BASE_URL", "https://127.0.0.1:1/v1")   # nothing listens here
    monkeypatch.setattr(tool, "collect_diff", lambda **_: "+print('x')\n")
    assert tool.main(["--staged"]) == 0, "an API outage must never block a commit"
    assert "skipped" in capsys.readouterr().err.lower()


def test_strict_mode_blocks_only_on_a_blocker(monkeypatch, capsys):
    monkeypatch.setenv("AI_ENABLED", "1")
    monkeypatch.setenv("AI_API_KEY", "sk-test-abcdefghijklmnopqrstuvwxyz")
    monkeypatch.setattr(tool, "collect_diff", lambda **_: "+print('x')\n")

    def fake_review(diff, *, config):
        return {"commit_message": "feat(x): y",
                "findings": [{"file": "a.py", "line": 3, "severity": "Major",
                              "issue": "i", "condition": "c"}]}

    monkeypatch.setattr(tool, "review", fake_review)
    assert tool.main(["--staged", "--strict"]) == 0

    def fake_blocker(diff, *, config):
        return {"commit_message": "feat(x): y",
                "findings": [{"file": "a.py", "line": 3, "severity": "Blocker",
                              "issue": "secret committed", "condition": "always"}]}

    monkeypatch.setattr(tool, "review", fake_blocker)
    assert tool.main(["--staged", "--strict"]) == 1
