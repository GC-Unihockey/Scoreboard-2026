#!/usr/bin/env python3
"""Starts and stops the games on the Video-Processing-Hub (VPH).

- Every game gets a free streamer engine (1 first, else 2). An engine that is
  busy with something else (started by hand) is never touched.
- The switcher records the program. A game that overlaps the game being
  recorded is not recorded, so in a chain of overlapping games the 1st, 3rd, ...
  are recorded.
- What was started is kept in a state file, so a restart of this service in the
  middle of a game neither loses nor repeats it.
"""
import json
import logging
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import requests

log = logging.getLogger("AutoStream")

ENGINES = (1, 2)
KEEP_STATE = timedelta(days=1)


class HubError(Exception):
    pass


class HubClient:
    """The few calls of the VPH control page API used here. Keys never reach a log or an exception."""

    def __init__(self, base: str, timeout: float = 5.0, action_timeout: float = 60.0):
        self.base = base.rstrip("/")
        self.timeout = timeout
        self.action_timeout = action_timeout  # a start may have to boot the container first
        self.session = requests.Session()

    def _call(self, method: str, path: str, body: Optional[dict] = None, timeout: Optional[float] = None) -> dict:
        try:
            r = self.session.request(method, self.base + path, json=body, timeout=timeout or self.timeout)
        except requests.RequestException as e:
            raise HubError(f"{method} {path}: {type(e).__name__}") from None
        if r.status_code != 200:
            text = r.text[:300]
            if body and body.get("key"):
                text = text.replace(body["key"], "***")
            raise HubError(f"{method} {path}: HTTP {r.status_code} {text}")
        try:
            data = r.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise HubError(f"{method} {path}: unexpected answer")
        return data

    def streamer_status(self) -> dict:
        return self._call("GET", "/api/streamer/status")

    def switcher_status(self) -> dict:
        return self._call("GET", "/api/switcher/status")

    def set_destination(self, engine: int, url: str, key: str) -> None:
        self._call("PATCH", f"/api/streamer/streams/{engine}", {"url": url, "key": key})

    def start_stream(self, engine: int) -> None:
        res = self._call("POST", f"/api/streamer/streams/{engine}/start", timeout=self.action_timeout)
        if res.get("errors"):
            raise HubError(f"start stream {engine}: {res['errors']}")

    def stop_stream(self, engine: int) -> None:
        self._call("POST", f"/api/streamer/streams/{engine}/stop", timeout=self.action_timeout)

    def start_record(self) -> Optional[str]:
        return self._call("POST", "/api/switcher/record/start", timeout=self.action_timeout).get("file")

    def stop_record(self) -> Optional[str]:
        return self._call("POST", "/api/switcher/record/stop", timeout=self.action_timeout).get("stopped")


class HubController:
    """tick() is called once per main loop. All decisions are made here.

    One entry per game (plan_id) in self.games:
      stream / record: None (not started) | "starting" | "on" | "done"
      record also "skipped" (overlaps the game being recorded)
    """

    def __init__(self, hub: HubClient, state_file: str,
                 fetch_game_status: Callable[[str], Optional[str]], status_every_s: float):
        self.hub = hub
        self.state_file = Path(state_file)
        self.fetch_game_status = fetch_game_status
        self.status_every_s = status_every_s
        self.games: Dict[str, Dict[str, Any]] = {}
        self.engines: Dict[int, Dict[str, Any]] = {}
        self.recording: Optional[bool] = None
        self.record_file: Optional[str] = None
        self.hub_ok: Optional[bool] = None
        self.hub_err = ""
        self.game_status: Dict[str, Optional[str]] = {}
        self._status_at: Dict[str, float] = {}
        self._said: Dict[str, str] = {}
        self.streamer_up = self.switcher_up = False
        self._load()

    # ---------- state file (no keys in it) ----------
    def _load(self) -> None:
        try:
            games = json.loads(self.state_file.read_text(encoding="utf-8"))
            for g in games.values():
                g["start"], g["stop"] = datetime.fromisoformat(g["start"]), datetime.fromisoformat(g["stop"])
            self.games = games
        except FileNotFoundError:
            pass
        except Exception as e:
            log.error("State file %s not readable (%s), starting empty", self.state_file, e)

    def _save(self) -> None:
        out = {k: {**g, "start": g["start"].isoformat(), "stop": g["stop"].isoformat()} for k, g in self.games.items()}
        tmp = self.state_file.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(out, indent=1), encoding="utf-8")
            os.replace(tmp, self.state_file)
        except OSError as e:
            self._say("state", f"State file not written: {e}", logging.ERROR)

    # ---------- helpers ----------
    def _say(self, topic: str, msg: str, level: int = logging.INFO) -> None:
        """Log a repeated condition once, until its text changes."""
        if self._said.get(topic) != msg:
            self._said[topic] = msg
            log.log(level, msg)

    @staticmethod
    def _active(g: Dict[str, Any]) -> bool:
        return g["stream"] in ("starting", "on") or g["record"] in ("starting", "on")

    def running(self) -> List[Dict[str, Any]]:
        return [g for g in self.games.values() if self._active(g)]

    def busy(self, now: datetime) -> bool:
        return any(now < g["stop"] for g in self.running())

    @property
    def waiting(self) -> bool:
        """A started stream is not live yet: look again soon."""
        return any(g["stream"] in ("starting", "on") and self.engines.get(g["engine"], {}).get("state") != "live"
                   for g in self.games.values())

    def _owner(self) -> Optional[Dict[str, Any]]:
        return next((g for g in self.games.values() if g["record"] in ("starting", "on")), None)

    def _engine_on(self, n: int) -> bool:
        return self.engines.get(n, {}).get("state", "off") != "off"

    def _free_engine(self) -> Optional[int]:
        used = {g["engine"] for g in self.games.values() if g["stream"] in ("starting", "on")}
        return next((n for n in ENGINES if n not in used and not self._engine_on(n)), None)

    # ---------- reading the hub ----------
    def _read(self) -> bool:
        try:
            st, sw = self.hub.streamer_status(), self.hub.switcher_status()
        except HubError as e:
            self.engines, self.recording, self.record_file = {}, None, None
            self.hub_ok, self.hub_err = False, str(e)
            self._say("hub", f"Hub NOT reachable ({e}), next try in the next loop", logging.WARNING)
            return False
        self.hub_ok, self.hub_err = True, ""
        self._say("hub", "Hub connection: OK")
        self.streamer_up, self.switcher_up = bool(st.get("reachable")), bool(sw.get("reachable"))
        # a container that is not running has nothing on; starting an engine or the recorder boots it
        self.engines = {int(k): v for k, v in (st.get("streams") or {}).items()} if self.streamer_up else {}
        self.recording = bool(sw.get("recording"))
        self.record_file = (sw.get("record") or {}).get("file")
        for n in ENGINES:
            e = self.engines.get(n, {})
            self._say(f"engine{n}", f"Engine {n}: {e.get('state', 'off')}" + (f" ({e['error']})" if e.get("error") else ""))
        self._say("rec", f"Switcher recording: {'ON' if self.recording else 'OFF'}")
        return True

    def _sync(self) -> None:
        """Compare our games with what the hub really does."""
        for g in self.running():
            if not self.streamer_up and g["stream"] == "starting":
                g["stream"], g["engine"] = None, None
            elif self.streamer_up and g["stream"] in ("starting", "on"):
                if self._engine_on(g["engine"]):
                    g["stream"] = "on"
                elif g["stream"] == "on":
                    log.warning("%s: engine %d was stopped outside this service, it stays stopped", g["name"], g["engine"])
                    g["stream"] = "done"
                else:
                    g["stream"], g["engine"] = None, None  # the start never arrived: try again
            if not self.switcher_up and g["record"] == "starting":
                g["record"] = None
            elif self.switcher_up and g["record"] in ("starting", "on"):
                same = self.recording and (not g["file"] or not self.record_file or g["file"] == self.record_file)
                if same:
                    g["record"], g["file"] = "on", g["file"] or self.record_file
                elif g["record"] == "on":
                    log.warning("%s: recording was stopped outside this service, it stays stopped", g["name"])
                    g["record"] = "done"
                else:
                    g["record"] = None

    # ---------- game status ----------
    def _finished(self, game_id: str) -> bool:
        if time.monotonic() - self._status_at.get(game_id, float("-inf")) >= self.status_every_s:
            self._status_at[game_id] = time.monotonic()
            status = self.fetch_game_status(game_id)
            log.info("Game status: Game_ID=%s %s -> %s", game_id, self.game_status.get(game_id), status)
            if status:
                self.game_status[game_id] = status
        return self.game_status.get(game_id) == "FINISHED"

    # ---------- actions ----------
    def _stop(self, g: Dict[str, Any], why: str) -> None:
        self._say("stop", f"STOP {g['name']}: {why}")
        if g["stream"] in ("starting", "on"):
            try:
                self.hub.stop_stream(g["engine"])
                g["stream"] = "done"
                self.engines.setdefault(g["engine"], {})["state"] = "off"
                log.info("  engine %d stopped", g["engine"])
            except HubError as e:
                self._say("stopfail", f"  stopping engine {g['engine']} failed, retry every loop: {e}", logging.ERROR)
        if g["record"] in ("starting", "on"):
            try:
                log.info("  recording stopped: %s", self.hub.stop_record())
                g["record"], self.recording = "done", False
            except HubError as e:
                self._say("recstopfail", f"  stopping the recording failed, retry every loop: {e}", logging.ERROR)

    def _start_stream(self, g: Dict[str, Any], plan) -> None:
        n = self._free_engine()
        if n is None:
            self._say("noengine", f"{g['name']}: no free engine, waiting", logging.WARNING)
            return
        self._said.pop("noengine", None)
        try:
            self.hub.set_destination(n, plan.stream_server, plan.stream_key)
            # saved before the start: if the answer gets lost, the next loop finds the engine on and adopts it
            g["stream"], g["engine"] = "starting", n
            self._save()
            self.hub.start_stream(n)
            g["stream"] = "on"
            self.engines.setdefault(n, {})["state"] = "connecting"
            self._said.pop("startfail", None)
            log.info("START %s: engine %d, server=%s", g["name"], n, plan.stream_server)
        except HubError as e:
            self._say("startfail", f"{g['name']}: start on engine {n} failed, retry every loop: {e}", logging.ERROR)

    def _start_record(self, g: Dict[str, Any]) -> None:
        owner = self._owner()
        if owner is not None:
            if owner["stop"] > g["start"]:   # the streams overlap
                log.info("%s: overlaps %s, which is being recorded -> not recorded", g["name"], owner["name"])
                g["record"] = "skipped"
            return
        if self.recording:
            self._say("recbusy", f"{g['name']}: the switcher is already recording (by hand), left alone", logging.WARNING)
            return
        self._said.pop("recbusy", None)
        try:
            g["record"], g["file"] = "starting", None
            self._save()
            g["file"] = self.hub.start_record()
            g["record"], self.recording = "on", True
            self._said.pop("recfail", None)
            log.info("RECORD %s: %s", g["name"], g["file"])
        except HubError as e:
            self._say("recfail", f"{g['name']}: recording failed, retry every loop: {e}", logging.ERROR)

    # ---------- one loop ----------
    def tick(self, plans: List[Any], now: datetime, stream_auto: bool, record_auto: bool) -> None:
        for k in [k for k, g in self.games.items() if g["stop"] < now - KEEP_STATE and not self._active(g)]:
            del self.games[k]

        if not self._read():
            return
        self._sync()

        # stops first, so a game starting in the same loop finds a free engine and recorder
        for g in self.running():
            if now >= g["stop"]:
                self._stop(g, "stop time reached")
            elif self._finished(g["game_id"]):
                g["ended"] = True
                self._stop(g, "game is FINISHED")

        for p in sorted((p for p in plans if min(p.start_time, p.record_start_time) <= now < p.stop_time), key=lambda p: p.start_time):
            g = self.games.get(p.plan_id)
            want_stream = stream_auto and now >= p.start_time and (g is None or g["stream"] is None)
            want_record = record_auto and now >= p.record_start_time and (g is None or g["record"] is None)
            if not (want_stream or want_record) or (g and g["ended"]):
                continue
            if g is None:
                g = {"name": f"{p.liga} {p.short_title} ({p.game_id})", "game_id": p.game_id,
                     "start": p.start_time, "stop": p.stop_time, "ended": False,
                     "stream": None, "engine": None, "record": None, "file": None}
                self.games[p.plan_id] = g
            if now > p.game_start and self._finished(p.game_id):
                log.info("%s: already FINISHED, not started", g["name"])
                g["ended"] = True
                continue
            if want_stream:
                self._start_stream(g, p)
            if want_record:
                self._start_record(g)

        self._save()
