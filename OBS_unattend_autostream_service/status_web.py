#!/usr/bin/env python3
"""Status of auto_stream.py as JSON on /state.json, without stream keys.

auto_stream.py builds a plain dict snapshot once per main loop tick and hands it to
StatusStore.update(). It is shown on the control page (Control_Page, http://192.168.10.210/control/).
"""
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, Optional


class StatusStore:
    """Holds the latest status snapshot (whole-dict replacement, no lock needed)."""

    def __init__(self):
        self.latest: Dict[str, Any] = {}

    def update(self, snapshot: Dict[str, Any]) -> None:
        self.latest = snapshot

    def get(self) -> Dict[str, Any]:
        return self.latest


def state_json(s: Dict[str, Any]) -> bytes:
    """The snapshot for the control page, without the stream keys."""
    plans = [{k: v for k, v in p.items() if k != "stream_key"} for p in s.get("upcoming_plans", [])]
    return json.dumps({**s, "upcoming_plans": plans}, ensure_ascii=False, default=str).encode("utf-8")


class _Handler(BaseHTTPRequestHandler):
    store: Optional[StatusStore] = None

    def log_message(self, *args):   # the control page polls: do not fill the journal
        pass

    def do_GET(self):
        if self.path == "/state.json":
            body = state_json(self.store.get() if self.store else {})
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Not found")


def run_web(store: StatusStore, port: int) -> None:
    _Handler.store = store
    server = HTTPServer(("0.0.0.0", port), _Handler)
    server.serve_forever()
