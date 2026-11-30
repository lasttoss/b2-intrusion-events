"""A stand-in for a Kakao Work incoming webhook, for when the real URL is not available.

It answers 200 with a small JSON body and prints what it received, so the transport, the payload shape, the
retry ladder and the dead letter can all be exercised without a workspace. Use it as the honest fallback:
NOTIFY_TRANSPORT=kakao_work_webhook NOTIFY_WEBHOOK_URL=http://127.0.0.1:8787/hook python -m b2.notify --once
"""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, HTTPServer

RECEIVED: list[dict] = []


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:                                    # noqa: N802 (http.server naming)
        length = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(length).decode("utf-8", "replace")
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = {"raw": raw}
        RECEIVED.append(body)
        print(f"[mock] #{len(RECEIVED)} {json.dumps(body, ensure_ascii=False)[:400]}", flush=True)
        out = json.dumps({"result": True, "received": len(RECEIVED)}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *_args) -> None:
        pass


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", 8787), Handler).serve_forever()
