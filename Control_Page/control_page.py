#!/usr/bin/env python3
"""Control page of the Script Host: scoreboard listener, stream key generator, auto stream.

Runs next to the services (it can start them when they are off) and reads their own
data: scoreboard :8080/state and /subscribers, auto stream :8081/state.json. Only the units
and actions in SERVICES and BOOT can be used. Stream keys can be written to the plan, never read.
 All links are relative, so it works below /control behind another server.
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
BACKUP_DIR = Path(os.environ.get("CONTROL_BACKUPS", Path(__file__).resolve().parent / "plan_backups"))
KEEP_BACKUPS = 30
SYSTEMCTL = ["sudo", "-n", "/usr/bin/systemctl"]

SERVICES = {
    "scoreboard": ("scoreboard.service", ("start", "stop", "restart")),
    "streamdata": ("update-streamdata.service", ("start",)),
    "autostream": ("auto_stream.service", ("start", "stop", "restart")),
}
# what the "on boot" switch turns on and off; the generator is started by its timer
BOOT = {
    "scoreboard": (["enable", "scoreboard.service"], ["disable", "scoreboard.service"]),
    "streamdata": (["enable", "--now", "update-streamdata.timer"], ["disable", "--now", "update-streamdata.timer"]),
    "autostream": (["enable", "auto_stream.service"], ["disable", "auto_stream.service"]),
}
LOG_LINES = 200
MAX_BODY = 4096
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


def parse_row(row):
    """(game, server, key) of a plan row, or None for the header and broken rows."""
    if len(row) < 5 or row[0].strip().lower() in ("liga", "league"):
        return None
    try:
        t = datetime.strptime(f"{row[3].strip()} {row[4].strip()}", "%d.%m.%Y %H:%M:%S")
    except ValueError:
        return None
    server, key = (row[5].strip(), row[6].strip()) if len(row) >= 7 else ("", "")
    return {"liga": row[0].strip(), "title": row[1].strip(), "game_id": row[2].strip(), "start": t.isoformat(),
            "server": server, "ready": bool(server and key)}, key


def read_plan(path, now):
    """Games from today on. The key itself never leaves this function."""
    games, default = [], ""
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.reader(f, delimiter=";"):
            r = parse_row(row)
            if r is None:
                continue
            default = r[0]["server"] or default
            if r[0]["start"][:10] >= now.date().isoformat():
                games.append(r[0])
    return {"games": sorted(games, key=lambda g: g["start"]), "default_server": default, "error": None}


class Refused(Exception):
    def __init__(self, code, text):
        super().__init__(text)
        self.code = code


def save_key(path, game_id, start, server, key, replace=False):
    """Set server and key of one game. Every other byte of the file stays as it is."""
    if not re.fullmatch(r"rtmps?://[!-~]{1,290}", server) or re.search(r'[;"]', server):
        raise Refused(400, "The server must start with rtmp:// or rtmps:// and may not contain spaces, ; or quotes")
    if not re.fullmatch(r"[!-~]{4,300}", key) or re.search(r'[;"]', key):
        raise Refused(400, "The key must have at least 4 characters and may not contain spaces, ; or quotes")
    path = Path(path)
    raw = path.read_bytes()
    lines = raw.decode("utf-8").splitlines(keepends=True)
    hits = []
    for i, line in enumerate(lines):
        row = line.lstrip("\ufeff").rstrip("\r\n").split(";")
        r = parse_row(row)
        if r and r[0]["game_id"] == game_id and r[0]["start"] == start:
            hits.append((i, row, r[1]))
    if len(hits) != 1:
        raise Refused(409, "Game not found in the plan, it may have changed: reload the page" if not hits
                      else "This game is in the plan more than once: edit the file by hand")
    i, row, old = hits[0]
    if '"' in lines[i] or len(row) > 7:
        raise Refused(409, "This row has an unusual format: edit the file by hand")
    if old and not replace:
        raise Refused(409, "This game has a key by now: reload the page")
    end = lines[i][len(lines[i].rstrip("\r\n")):]
    bom = "\ufeff" if lines[i].startswith("\ufeff") else ""
    lines[i] = bom + ";".join((row + ["", ""])[:5] + [server, key]) + end
    new = "".join(lines).encode("utf-8")

    BACKUP_DIR.mkdir(mode=0o700, exist_ok=True)
    backup = BACKUP_DIR / f"Stream_Planning_{datetime.now():%Y%m%d-%H%M%S-%f}.csv"
    with open(os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(raw)
    for f in sorted(BACKUP_DIR.glob("Stream_Planning_*.csv"))[:-KEEP_BACKUPS]:
        f.unlink()

    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_bytes(new)
        if path.read_bytes() != raw:
            raise Refused(409, "The plan was changed at the same moment: try again")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    if path.read_bytes() != new:
        raise Refused(500, f"The plan does not contain what was written. Copy from before: {backup.name}")


class Collector:
    def __init__(self):
        self.lock = threading.Lock()
        self.at = self.csv_at = float("-inf")
        self.state, self.plan = {}, {}

    def _plan(self):
        if time.monotonic() - self.csv_at >= CSV_TTL_S:
            self.csv_at = time.monotonic()
            try:
                self.plan = read_plan(CSV_PATH, datetime.now())
            except (OSError, UnicodeDecodeError) as e:
                self.plan = {"games": [], "error": f"Plan not readable: {e}"}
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
            t = show("update-streamdata.timer", "NextElapseUSecRealtime", "ActiveState", "UnitFileState")
            sd["on_boot"] = t.get("UnitFileState") == "enabled"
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
        who = self.headers.get("X-Forwarded-For") or self.client_address[0]
        try:
            body = self._body()
            with action_lock:
                if p == ["api", "plan", "key"]:
                    self._save_key(body, who)
                elif len(p) == 4 and p[:2] == ["api", "service"] and p[2] in SERVICES:
                    self._service(p[2], p[3], body, who)
                else:
                    raise Refused(404, "unknown request")
        except Refused as e:
            return self._send(e.code, {"error": str(e)})
        self._send(200, collector.get(fresh=True))

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 <= n <= MAX_BODY:
                raise Refused(413, "request too large")
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            raise Refused(400, "invalid JSON")
        if not isinstance(body, dict):
            raise Refused(400, "invalid JSON")
        return body

    def _service(self, name, action, body, who):
        if action == "boot" and isinstance(body.get("enabled"), bool):
            args = BOOT[name][0 if body["enabled"] else 1]
        elif action in SERVICES[name][1]:
            args = [action, SERVICES[name][0]]
        else:
            raise Refused(404, "unknown request")
        log.info("%s (from %s)", " ".join(args), who)
        code, _, err = run(SYSTEMCTL + args, timeout=60)
        if code:
            log.error("%s failed: %s", " ".join(args), err)
            raise Refused(502, f"{' '.join(args)} failed: {err or code}")

    def _save_key(self, body, who):
        v = [body.get(k) for k in ("game_id", "start", "server", "key")]
        if not all(isinstance(x, str) for x in v):
            raise Refused(400, "game_id, start, server and key are needed")
        if show(SERVICES["streamdata"][0], "ActiveState").get("ActiveState") == "activating":
            raise Refused(409, "The stream key generator is writing the plan right now: try again in a few seconds")
        try:
            save_key(CSV_PATH, *v, replace=body.get("replace") is True)
        except (OSError, UnicodeDecodeError) as e:
            log.error("plan not written: %s", e)
            raise Refused(502, f"Plan not written, is it open in Excel? ({e})")
        log.info("stream key of game %s saved (from %s)", v[0], who)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    log.info("Control page on http://%s:%d%s/", BIND, PORT, PREFIX)
    ThreadingHTTPServer((BIND, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
