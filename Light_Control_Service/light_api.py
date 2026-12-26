"""REST API around hardau_light.py: light control for Companion and others.

  GET  /light/status       reads the states, switches nothing
  POST /light/training     switches the light (also: tv, wettkampf, aus)

POST needs "Content-Type: application/json". The body {"dry_run": true} only says what would be sent.
Python standard library only. See service/Service.md.
"""
import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import hardau_light

BIND = os.environ.get("LIGHT_BIND", "127.0.0.1")
PORT = int(os.environ.get("LIGHT_PORT", "8083"))
CACHE = 2       # seconds a status is reused, so several polling clients do not add sessions on the eibPort
MAX_BODY = 1000

log = logging.getLogger("light_api")
eib_lock = threading.Lock()     # one session at a time, presses are sent one after the other
_cache = (0.0, None)


def status(fresh=False):
    global _cache
    with eib_lock:
        if fresh or _cache[1] is None or time.monotonic() - _cache[0] > CACHE:
            _cache = (time.monotonic(), hardau_light.read_status())
        states = _cache[1]
    return {"active": ",".join(n for n, v in states.items() if v), "states": states}


def switch(name):
    global _cache
    with eib_lock:
        _cache = (0.0, None)
        return hardau_light.send(name)


class Handler(BaseHTTPRequestHandler):
    timeout = 20

    def log_message(self, *a):
        pass

    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _parts(self):
        return [p for p in self.path.split("?", 1)[0].split("/") if p]

    def do_GET(self):
        p = self._parts()
        if p == ["light", "status"]:
            try:
                return self._send(200, status())
            except Exception as e:
                log.error("status not read: %s", e)
                return self._send(502, {"error": f"light control: {e}"})
        if len(p) == 2 and p[0] == "light" and p[1] in hardau_light.COMMANDS:
            return self._send(405, {"error": "use POST to switch the light"})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        # a foreign web page cannot send this content type without a CORS check, which is never granted
        if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            return self._send(415, {"error": "Content-Type must be application/json"})
        p = self._parts()
        if len(p) != 2 or p[0] != "light" or p[1] not in hardau_light.COMMANDS:
            return self._send(404, {"error": "unknown command", "commands": list(hardau_light.COMMANDS)})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 <= n <= MAX_BODY:
                return self._send(413, {"error": "request too large"})
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._send(400, {"error": "invalid JSON"})
        if not isinstance(body, dict) or not isinstance(body.get("dry_run", False), bool) or set(body) - {"dry_run"}:
            return self._send(400, {"error": 'body must be empty, {} or {"dry_run": true}'})
        name, who = p[1], self.client_address[0]
        if body.get("dry_run"):
            return self._send(200, {"command": name, "dry_run": True, "address": hardau_light.COMMANDS[name][0]})
        try:
            confirmed = switch(name)
        except Exception as e:
            log.error("%s from %s failed: %s", name, who, e)
            return self._send(502, {"command": name, "error": f"light control: {e}"})
        log.info("%s from %s, %s", name, who, "confirmed" if confirmed else "sent but NOT confirmed")
        if not confirmed:
            return self._send(504, {"command": name, "error": "sent, but the light control did not confirm it"})
        self._send(200, {"command": name, "confirmed": True})


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    log.info("Light API on http://%s:%d/light/status", BIND, PORT)
    ThreadingHTTPServer((BIND, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
