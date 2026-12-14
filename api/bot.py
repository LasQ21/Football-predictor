"""Vercel Function for the cloud bot: Telegram webhook, Vercel Cron and the Mini App's wake-ups.

All the logic is in football_predictor.cloud (tested there); this file only adapts Vercel's
BaseHTTPRequestHandler to cloud.handle_http."""

import json
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from football_predictor import cloud  # noqa: E402

MAX_BODY = 1_000_000


class handler(BaseHTTPRequestHandler):  # noqa: N801 (the name Vercel looks for)
    def _serve(self, method: str) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(min(length, MAX_BODY)) if length else b""
        status, payload = cloud.handle_http(method, dict(self.headers.items()), body)
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        self._serve("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._serve("POST")
