#!/usr/bin/env python3
"""Control page of the Script Host: scoreboard listener, stream key generator, auto stream.

Runs next to the services (it can start them when they are off) and reads their own
pages: scoreboard :8080/state, auto stream :8081/state.json. Only the units and actions
in SERVICES can be used. All links are relative, so it works below /control behind another server.
"""
import csv
import json
import logging
import os
import re
import subprocess
import threading
import time
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BIND = os.environ.get("CONTROL_BIND", "127.0.0.1")
PORT = int(os.environ.get("CONTROL_PORT", "8082"))
PREFIX = "/control"
SCOREBOARD_URL = os.environ.get("CONTROL_SCOREBOARD", "http://127.0.0.1:8080")
AUTOSTREAM_URL = os.environ.get("CONTROL_AUTOSTREAM", "http://127.0.0.1:8081")
CSV_PATH = os.environ.get("CONTROL_CSV", "/mnt/One_Drive/01_GC_Streaming_Sharing/Stream_Planning.csv")
SYSTEMCTL = ["sudo", "-n", "/usr/bin/systemctl"]

SERVICES = {
    "scoreboard": ("scoreboard.service", ("start", "stop", "restart")),
    "streamdata": ("update-streamdata.service", ("start",)),
    "autostream": ("auto_stream.service", ("start", "stop", "restart")),
}
LOG_LINES = 40
STATE_TTL_S = 1.0
CSV_TTL_S = 30.0

log = logging.getLogger("ControlPage")


def run(cmd, timeout=10):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", "timed out"
    except OSError as e:
        return 127, "", str(e)


def show(unit, *props):
    _, out, _ = run(["systemctl", "show", unit, "-p", ",".join(props)])
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def fetch(url):
    try:
        with urllib.request.urlopen(url, timeout=2) as r:
            return json.loads(r.read())
    except Exception:
        return None


def read_plan(path, now):
    """Games from today on. The key itself never leaves this function."""
    games = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.reader(f, delimiter=";"):
            if len(row) < 5 or row[0].strip().lower() in ("liga", "league"):
                continue
            try:
                t = datetime.strptime(f"{row[3].strip()} {row[4].strip()}", "%d.%m.%Y %H:%M:%S")
            except ValueError:
                continue
            if t.date() >= now.date():
                games.append({"liga": row[0].strip(), "title": row[1].strip(), "game_id": row[2].strip(),
                              "start": t.isoformat(),
                              "ready": len(row) >= 7 and bool(row[5].strip() and row[6].strip())})
    return sorted(games, key=lambda g: g["start"])


class Collector:
    def __init__(self):
        self.lock = threading.Lock()
        self.at = self.csv_at = float("-inf")
        self.state, self.plan = {}, {"games": [], "error": None}

    def _plan(self):
        if time.monotonic() - self.csv_at >= CSV_TTL_S:
            self.csv_at = time.monotonic()
            try:
                self.plan = {"games": read_plan(CSV_PATH, datetime.now()), "error": None}
            except OSError as e:
                self.plan = {"games": [], "error": f"Plan not readable: {e.strerror}"}
        return self.plan

    def _service(self, name):
        s = show(SERVICES[name][0], "ActiveState", "SubState", "Result", "UnitFileState", "ActiveEnterTimestamp",
                 "ExecMainExitTimestamp", "NRestarts")
        return {"active": s.get("ActiveState", "unknown"), "result": s.get("Result"),
                "on_boot": s.get("UnitFileState") == "enabled", "since": s.get("ActiveEnterTimestamp"),
                "ended": s.get("ExecMainExitTimestamp"), "restarts": s.get("NRestarts")}

    def get(self, fresh=False):
        with self.lock:
            if fresh:
                self.at = self.csv_at = float("-inf")
            if time.monotonic() - self.at < STATE_TTL_S:
                return self.state
            sb, sd, au = (self._service(n) for n in SERVICES)
            sb["score"] = fetch(SCOREBOARD_URL + "/state") if sb["active"] == "active" else None
            sb["subscribers"] = (fetch(SCOREBOARD_URL + "/subscribers") or {}).get("subscribers") if sb["score"] else None
            au["status"] = fetch(AUTOSTREAM_URL + "/state.json") if au["active"] == "active" else None
            t = show("update-streamdata.timer", "NextElapseUSecRealtime", "ActiveState")
            sd["next"] = t.get("NextElapseUSecRealtime") if t.get("ActiveState") == "active" else None
            _, out, _ = run(["journalctl", "-u", SERVICES["streamdata"][0], "--no-pager", "-o", "cat", "-n", "60"])
            m = re.findall(r"Added=(\d+) \| Existing=(\d+)", out)
            sd["last"] = {"added": int(m[-1][0]), "existing": int(m[-1][1])} if m else None
            sd["plan"] = self._plan()
            self.state = {"now": datetime.now().isoformat(timespec="seconds"),
                          "scoreboard": sb, "streamdata": sd, "autostream": au}
            self.at = time.monotonic()
            return self.state


collector = Collector()
action_lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    page = Path(__file__).resolve().parent / "index.html"
    timeout = 20

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", **headers):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), v)
        self.end_headers()
        self.wfile.write(data)

    def _parts(self):
        path = self.path.split("?", 1)[0]
        if path == PREFIX:
            return None
        if path.startswith(PREFIX + "/"):
            path = path[len(PREFIX):]
        return [p for p in path.split("/") if p]

    def do_GET(self):
        p = self._parts()
        if p is None:
            return self._send(307, b"", "text/plain", Location=PREFIX + "/")
        if not p:
            return self._send(200, self.page.read_bytes(), "text/html; charset=utf-8", X_Frame_Options="DENY")
        if p == ["api", "state"]:
            return self._send(200, collector.get())
        if len(p) == 3 and p[:2] == ["api", "log"] and p[2] in SERVICES:
            _, out, err = run(["journalctl", "-u", SERVICES[p[2]][0], "--no-pager", "-o", "short", "-n", "2000"])
            lines = [x for x in out.splitlines() if '"GET /' not in x]   # polling of the scoreboard page
            return self._send(200, {"log": "\n".join(lines[-LOG_LINES:]) or err})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        p = self._parts() or []
        # a foreign web page cannot send this content type without a CORS check, which is never granted
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            return self._send(415, {"error": "Content-Type must be application/json"})
        if len(p) != 4 or p[:2] != ["api", "service"] or p[2] not in SERVICES or p[3] not in SERVICES[p[2]][1]:
            return self._send(404, {"error": "unknown service or action"})
        unit, action = SERVICES[p[2]][0], p[3]
        log.info("%s %s (from %s)", action, unit, self.headers.get("X-Forwarded-For") or self.client_address[0])
        with action_lock:
            code, _, err = run(SYSTEMCTL + [action, unit], timeout=60)
        if code:
            log.error("%s %s failed: %s", action, unit, err)
            return self._send(502, {"error": f"{action} failed: {err or code}"})
        self._send(200, collector.get(fresh=True))


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    log.info("Control page on http://%s:%d%s/", BIND, PORT, PREFIX)
    ThreadingHTTPServer((BIND, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
