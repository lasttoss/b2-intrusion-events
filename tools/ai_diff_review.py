#!/usr/bin/env python3
"""Read a git diff, ask an OpenAI-compatible model to review it, print the result.

Used by the pre-commit hook (staged changes) and by the CI pull-request job
(``--base dev``). It does two things a reviewer would otherwise do by hand:

1. propose a Conventional Commits message,
2. list findings with ``file:line`` and a severity, in the same Blocker/Critical/
   Major/Minor scale the repository uses for human review.

The tool is advisory by default. It exits non-zero only with ``--strict`` and
only when a Blocker is present. If AI is off, unconfigured, or the endpoint is
down, it prints why and exits 0 -- a commit is never blocked by an API outage.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

from b2.llm import LlmConfig, LlmDisabled, LlmError, chat_json  # noqa: E402

log = logging.getLogger("orb.ai_diff_review")

SEVERITIES = ["Blocker", "Critical", "Major", "Minor"]

REVIEW_SCHEMA = {
    "name": "diff_review",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {
            "commit_message": {
                "type": "string",
                "description": "Conventional Commits message, English, <=72 char subject, "
                               "body only if it explains a decision",
            },
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "file": {"type": "string"},
                        "line": {"type": "integer"},
                        "severity": {"type": "string", "enum": SEVERITIES},
                        "issue": {"type": "string"},
                        "condition": {
                            "type": "string",
                            "description": "under which circumstances this becomes an incident",
                        },
                    },
                    "required": ["file", "severity", "issue", "condition"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["commit_message", "findings"],
        "additionalProperties": False,
    },
}

SYSTEM_PROMPT = (
    "You are a senior engineer reviewing a diff before it is committed. "
    "Answer only with the requested JSON. Grade findings by consequence: "
    "Blocker = breaks the build, leaks a secret, or corrupts data; "
    "Critical = wrong result in normal use; Major = wrong result in an edge case "
    "or a maintainability trap; Minor = style. "
    "If a finding cannot state the condition under which it becomes an incident, it is Minor. "
    "Do not invent files that are not in the diff."
)

# Anything that looks like a credential is removed before the diff leaves the machine.
SECRET_PATTERNS = [
    (re.compile(r"(ghp_|gho_|ghs_|github_pat_)[A-Za-z0-9_]{10,}"), "<redacted>"),
    (re.compile(r"sk-[A-Za-z0-9_\-]{16,}"), "<redacted>"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "<redacted>"),
    (re.compile(r"(?i)(authorization:\s*bearer\s+)\S+"), r"\1<redacted>"),
    (re.compile(r"(?i)(api[_-]?key\s*[=:]\s*)\S+"), r"\1<redacted>"),
    (re.compile(r"(?i)(password\s*[=:]\s*)\S+"), r"\1<redacted>"),
    (re.compile(r"(?i)(rtsp://)[^@\s/]+@"), r"\1<redacted>@"),
]


def redact(text: str) -> tuple[str, int]:
    """Strip secret-looking strings; return the text and how many were removed."""
    hits = 0
    for pattern, repl in SECRET_PATTERNS:
        text, count = pattern.subn(repl, text)
        hits += count
    return text, hits


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout


def collect_diff(*, staged: bool, base: str | None, max_bytes: int) -> str:
    if staged:
        diff = git("diff", "--staged", "--unified=3")
        files = git("diff", "--staged", "--name-only").split()
    else:
        base = base or "dev"
        # a branch that does not exist yet (first run) compares against the empty tree
        diff = git("diff", f"{base}...HEAD", "--unified=3")
        files = git("diff", f"{base}...HEAD", "--name-only").split()
    if not diff.strip():
        return ""
    header = "Files changed:\n" + "\n".join(f"- {f}" for f in files) + "\n\nDiff:\n"
    body = header + diff
    if len(body.encode()) > max_bytes:
        body = body.encode()[:max_bytes].decode(errors="ignore") + "\n\n[diff truncated]"
    return body


def review(diff: str, *, config: LlmConfig) -> dict:
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"Review this diff.\n\n{diff}"},
    ]
    return chat_json(messages, schema=REVIEW_SCHEMA, config=config)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AI review of a git diff (OpenAI-compatible API)")
    parser.add_argument("--staged", action="store_true", help="review staged changes (pre-commit)")
    parser.add_argument("--base", default="dev", help="branch to diff against when not --staged (default: dev)")
    parser.add_argument("--strict", action="store_true", help="exit 1 when a Blocker is found")
    parser.add_argument("--json", action="store_true", help="print the raw JSON result")
    parser.add_argument("--write-file", default="", help="write the JSON result to this path")
    parser.add_argument("--max-bytes", type=int,
                        default=int(os.getenv("AI_MAX_DIFF_BYTES") or 24000))
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    config = LlmConfig.from_env()
    if not config.enabled:
        print("AI review skipped: AI_ENABLED=0 or AI_API_KEY unset "
              "(set AI_ENABLED=1 plus AI_BASE_URL / AI_MODEL / AI_API_KEY to enable)")
        return 0

    try:
        diff = collect_diff(staged=args.staged, base=args.base, max_bytes=args.max_bytes)
    except subprocess.CalledProcessError as exc:
        print(f"AI review skipped: git failed ({exc.returncode})", file=sys.stderr)
        return 0
    if not diff:
        print("AI review skipped: no diff")
        return 0

    clean, secrets = redact(diff)
    if secrets:
        print(f"redacted {secrets} credential-like string(s) before sending", file=sys.stderr)

    try:
        result = review(clean, config=config)
    except LlmDisabled:
        print("AI review skipped: AI is disabled")
        return 0
    except LlmError as exc:
        print(f"AI review skipped: {exc}", file=sys.stderr)
        return 0

    if args.write_file:
        Path(args.write_file).write_text(json.dumps(result, indent=2))
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"\nproposed commit message:\n  {result.get('commit_message', '').strip()}\n")
        findings = result.get("findings") or []
        if not findings:
            print("findings: none")
        else:
            print(f"findings ({len(findings)}):")
            for f in findings:
                print(f"  [{f['severity']}] {f['file']}:{f.get('line', 0)} — {f['issue']}")
                if f.get("condition"):
                    print(f"      becomes an incident when: {f['condition']}")

    blockers = [f for f in result.get("findings") or [] if f.get("severity") == "Blocker"]
    if args.strict and blockers:
        print(f"\n{len(blockers)} Blocker finding(s) — refusing to continue because --strict was given",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
