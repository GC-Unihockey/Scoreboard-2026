#!/usr/bin/env python3
import csv
import sys
import threading
import time
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, date
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Optional, List, Tuple, Dict

import requests

from hub_control import HubClient, HubController
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import host_settings
from status_web import StatusStore, run_web as run_status_web


# -------------------------
# CONFIG
# -------------------------
TIMEZONE = "Europe/Zurich"

# Companion HTTP API
COMPANION_IP = "192.168.10.111"
COMPANION_PORT = 8000
COMPANION_VAR_STREAM = "Stream_Auto"
COMPANION_VAR_RECORD = "Record_Auto"

# Update this variable with today's leagues list
COMPANION_VAR_GAME_LIST_TODAY = "Game_List_Today"

# CSV (which file: selected on the control page, see host_settings.py)
CSV_SEPARATOR = ";"  # can be "," or ";"

# Timing (minutes)
# How long before the game stream and recording start: set on the control page, see host_settings.py
DURATION_MINUTES = 180 #150

# Reload CSV only while no game of this service is running
CSV_RELOAD_IDLE_EVERY_SECONDS = 5 * 60

# Loop / logging
MAIN_LOOP_SECONDS = 30
UPCOMING_LIST_COUNT = 5

# Check game status every 5 minutes to early-stop if FINISHED
GAME_STATUS_CHECK_EVERY_SECONDS = 5 * 60
UNIHOCKEY_GAME_API_BASE = "https://www.unihockey.live/api/game"
UNIHOCKEY_HTTP_TIMEOUT = 10

# Video-Processing-Hub (control page API). Inputs, audio and quality of both engines are set there by hand.
HUB_URL = "http://192.168.10.222"

# What was started (survives a restart of this service)
STATE_FILE = str(Path(__file__).resolve().parent / "auto_stream_state.json")

# Loop time while a started stream is not live yet
WAITING_LOOP_SECONDS = 5

# HTTP behavior (Companion)
HTTP_CONNECT_TIMEOUT = 0.7
HTTP_READ_TIMEOUT = 0.7

# Read-only HTML status page (local diagnostics)
STATUS_WEB_PORT = 8081


# -------------------------
# LOGGING
# -------------------------
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("AutoStream")


# -------------------------
# DATA MODEL
# -------------------------
@dataclass(frozen=True)
class GamePlan:
    plan_id: str               # UNIQUE per CSV entry (fixes repeated Game_ID tests)
    liga: str
    short_title: str
    game_id: str               # Used for Unihockey API
    game_start: datetime
    start_time: datetime
    stop_time: datetime
    record_start_time: datetime
    stream_server: Optional[str]
    stream_key: Optional[str]


# -------------------------
# HELPERS
# -------------------------
def fmt_dt(dt: datetime) -> str:
    return dt.strftime("%d.%m.%Y %H:%M:%S")


def fmt_td(seconds: float) -> str:
    s = int(seconds)
    sign = "-" if s < 0 else ""
    s = abs(s)
    h = s // 3600
    m = (s % 3600) // 60
    sec = s % 60
    if h > 0:
        return f"{sign}{h}h {m:02d}m {sec:02d}s"
    return f"{sign}{m}m {sec:02d}s"


def onoff(v: bool | int) -> str:
    return "ON" if bool(v) else "OFF"


def auto_mode(stream_auto: int, record_auto: int) -> str:
    if stream_auto and record_auto:
        return "STREAM+RECORD"
    if stream_auto:
        return "STREAM"
    if record_auto:
        return "RECORD"
    return "NONE"


# -------------------------
# COMPANION
# -------------------------
_session = requests.Session()
_last_companion_err: str = ""


def companion_get_custom_var(name: str) -> Optional[str]:
    url = f"http://{COMPANION_IP}:{COMPANION_PORT}/api/custom-variable/{name}/value"
    try:
        r = _session.get(url, timeout=(HTTP_CONNECT_TIMEOUT, HTTP_READ_TIMEOUT))
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code} for {url} body={r.text!r}")
        return r.text.strip()
    except Exception as e:
        global _last_companion_err
        _last_companion_err = str(e)
        return None


def companion_set_custom_var(name: str, value: str) -> bool:
    url = f"http://{COMPANION_IP}:{COMPANION_PORT}/api/custom-variable/{name}/value"

    log.info(
        "COMPANION SET: $(custom:%s) <= %d chars (%d lines) via POST query-param",
        name,
        len(value),
        0 if not value else (value.count("\n") + 1),
    )
    log.info("COMPANION SET URL: %s", url)
    log.info("COMPANION SET VALUE (repr): %r", value)

    try:
        r = _session.post(
            url,
            params={"value": value},
            timeout=(HTTP_CONNECT_TIMEOUT, HTTP_READ_TIMEOUT),
        )
        log.info("COMPANION SET HTTP: %s body=%r", r.status_code, r.text)

        ok = r.status_code in (200, 204)
        if ok:
            rb = companion_get_custom_var(name)
            log.info("COMPANION READBACK: $(custom:%s) => %r", name, rb)
        else:
            log.warning("COMPANION SET FAILED: status=%s body=%r", r.status_code, r.text)

        return ok

    except Exception as e:
        global _last_companion_err
        _last_companion_err = str(e)
        log.error("COMPANION SET EXCEPTION: %s", e)
        return False


def companion_get_flags_and_health() -> Tuple[int, int, bool, str]:
    s = companion_get_custom_var(COMPANION_VAR_STREAM)
    r = companion_get_custom_var(COMPANION_VAR_RECORD)

    def to01(x: Optional[str]) -> int:
        if x is None:
            return 0
        x = x.strip().strip('"')
        return 1 if x in ("1", "true", "True", "TRUE", "on", "ON") else 0

    ok = (s is not None) and (r is not None)
    err = "" if ok else _last_companion_err
    return to01(s), to01(r), ok, err


# -------------------------
# GAME LIST (TODAY)
# -------------------------
def build_game_list_today_value(plans: List[GamePlan], today_local: date) -> str:
    # Plans already filtered to only those with stream info
    todays = [p.liga for p in plans if p.game_start.date() == today_local]
    return "\n".join(todays)


# -------------------------
# CSV
# -------------------------
def load_game_plans(path: str, sep: str, tz: ZoneInfo) -> Tuple[List[GamePlan], int]:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(path)

    plans: List[GamePlan] = []
    skipped_missing_stream = 0

    with p.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f, delimiter=sep)
        for row in reader:
            if not row or len(row) < 7:
                continue
            if row[0].strip().lower() in ("liga", "league"):
                continue

            liga = row[0].strip()
            short_title = row[1].strip()
            game_id = row[2].strip()
            date_s = row[3].strip()
            time_s = row[4].strip()
            server = row[5].strip() or None
            key = row[6].strip() or None

            dt_naive = datetime.strptime(f"{date_s} {time_s}", "%d.%m.%Y %H:%M:%S")
            game_start = dt_naive.replace(tzinfo=tz)

            # Ignore games without complete stream info
            if not (server and key):
                skipped_missing_stream += 1
                continue

            # IMPORTANT: plan_id must be unique even if Game_ID repeats (e.g. your tests!)
            # and must not change with the start settings, or a running game would start again
            plan_id = f"{game_id}|{game_start.isoformat()}"

            plans.append(
                GamePlan(
                    plan_id=plan_id,
                    liga=liga,
                    short_title=short_title,
                    game_id=game_id,
                    game_start=game_start,
                    start_time=game_start,
                    stop_time=game_start,
                    record_start_time=game_start,
                    stream_server=server,
                    stream_key=key,
                )
            )

    plans.sort(key=lambda x: x.start_time)

    if skipped_missing_stream:
        log.info("CSV filter: skipped %d row(s) missing Stream URL and/or Stream key", skipped_missing_stream)

    return plans, skipped_missing_stream


# -------------------------
# UNIHOCKEY GAME STATUS
# -------------------------
_api_session = requests.Session()
_last_api_ok: Optional[bool] = None
_last_api_err: str = ""


def fetch_game_status(game_id: str) -> Optional[str]:
    global _last_api_ok, _last_api_err
    url = f"{UNIHOCKEY_GAME_API_BASE}/{game_id}"
    try:
        r = _api_session.get(url, headers={"accept": "application/json"}, timeout=UNIHOCKEY_HTTP_TIMEOUT)
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code} for {url} body={r.text!r}")
        data = r.json()
        _last_api_ok, _last_api_err = True, ""
        return (data.get("status") or "").strip() or None
    except Exception as e:
        _last_api_ok, _last_api_err = False, str(e)
        return None


# -------------------------
# SCHEDULE
# -------------------------
def apply_leads(plans: List[GamePlan], stream_lead: int, record_lead: int) -> List[GamePlan]:
    """The stream runs DURATION_MINUTES from its start; the recording ends with it."""
    out = []
    for p in plans:
        start = p.game_start - timedelta(minutes=stream_lead)
        out.append(replace(p, start_time=start, stop_time=start + timedelta(minutes=DURATION_MINUTES),
                           record_start_time=p.game_start - timedelta(minutes=record_lead)))
    return sorted(out, key=lambda p: p.start_time)


def loop_pause(plans: List[GamePlan], now: datetime, pause: float) -> float:
    """Wake up exactly when the next stream or recording starts or stops."""
    due = [(t - now).total_seconds() for p in plans for t in (p.start_time, p.record_start_time, p.stop_time) if t > now]
    return max(0.05, min([pause] + due))


def upcoming_plans(plans: List[GamePlan], now: datetime, n: int) -> List[GamePlan]:
    future = [p for p in plans if p.start_time > now]
    return future[:n]


def plan_to_status_dict(p: GamePlan, now: Optional[datetime] = None) -> Dict[str, object]:
    d = {
        "plan_id": p.plan_id,
        "liga": p.liga,
        "short_title": p.short_title,
        "game_id": p.game_id,
        "start_time": fmt_dt(p.start_time),
        "stop_time": fmt_dt(p.stop_time),
        "game_start": fmt_dt(p.game_start),
        "record_start_time": fmt_dt(p.record_start_time),
        "stream_server": p.stream_server,
        "stream_key": p.stream_key,
    }
    if now is not None:
        d["starts_in"] = fmt_td((p.start_time - now).total_seconds())
    return d


def log_upcoming(plans: List[GamePlan], now: datetime, n: int) -> None:
    up = upcoming_plans(plans, now, n)
    if not up:
        log.info("UPCOMING: none")
        return
    for i, p in enumerate(up, start=1):
        secs_to = (p.start_time - now).total_seconds()
        has_url = "yes" if p.stream_server else "no"
        has_key = "yes" if p.stream_key else "no"
        log.info(
            "UPCOMING #%d: %s %s (Plan_ID=%s Game_ID=%s) start=%s (in %s) stop=%s url=%s key=%s",
            i,
            p.liga,
            p.short_title,
            p.plan_id,
            p.game_id,
            fmt_dt(p.start_time),
            fmt_td(secs_to),
            fmt_dt(p.stop_time),
            has_url,
            has_key,
        )


# -------------------------
# MAIN
# -------------------------
def main():
    tz = ZoneInfo(TIMEZONE)

    log.info("Starting. Companion=%s:%s Hub=%s", COMPANION_IP, COMPANION_PORT, HUB_URL)

    status_store = StatusStore()
    threading.Thread(target=run_status_web, args=(status_store, STATUS_WEB_PORT), daemon=True).start()
    log.info("Status web page: http://0.0.0.0:%d/", STATUS_WEB_PORT)

    ctl = HubController(HubClient(HUB_URL), STATE_FILE, fetch_game_status, GAME_STATUS_CHECK_EVERY_SECONDS)
    for g in ctl.running():
        log.info("Continuing after restart: %s", g["name"])

    process_start = datetime.now(tz=tz)

    plans: List[GamePlan] = []
    last_csv_reload = 0.0
    last_csv_mtime = 0.0
    last_csv_reload_reason: Optional[str] = None
    last_csv_skipped = 0
    settings: Dict[str, object] = {}
    last_plan_file: Optional[Path] = None

    last_mode: Optional[str] = None
    last_companion: Optional[Tuple[bool, str]] = None
    last_sent_game_list_today: Optional[str] = None
    last_seen_local_date: date = process_start.date()

    while True:
        now = datetime.now(tz=tz)

        if now.date() != last_seen_local_date:
            log.info("DAY ROLLOVER: %s -> %s", last_seen_local_date, now.date())
            last_seen_local_date = now.date()
            last_sent_game_list_today = None
            last_csv_reload = 0.0

        # -------------------------
        # CSV reload
        # -------------------------
        new_settings = host_settings.load()
        if new_settings != settings:
            log.info("SETTINGS: %s", new_settings)
        leads_changed = any(new_settings[k] != settings.get(k) for k in ("stream_lead_min", "record_lead_min"))
        settings = new_settings
        plan_file = host_settings.plan_path(settings)
        file_changed = plan_file != last_plan_file

        try:
            mtime = plan_file.stat().st_mtime
        except OSError:
            mtime = 0.0

        csv_reloaded_this_loop = False
        if file_changed or not plans or not ctl.busy(now):
            due_time = (time.time() - last_csv_reload) >= CSV_RELOAD_IDLE_EVERY_SECONDS
            due_mtime = (mtime != 0.0 and mtime != last_csv_mtime)
            if file_changed or due_time or due_mtime or not plans:
                try:
                    reason = "file selected" if file_changed else "mtime change" if due_mtime else "timer/initial"
                    if file_changed:
                        plans = []   # never go on with the games of the other file
                    plans, last_csv_skipped = load_game_plans(str(plan_file), CSV_SEPARATOR, tz)
                    plans = apply_leads(plans, settings["stream_lead_min"], settings["record_lead_min"])
                    leads_changed = False
                    last_plan_file = plan_file
                    last_csv_reload = time.time()
                    last_csv_mtime = mtime
                    last_csv_reload_reason = reason
                    csv_reloaded_this_loop = True
                    log.info("CSV loaded: %d rows (%s)", len(plans), reason)
                    log_upcoming(plans, now, UPCOMING_LIST_COUNT)
                except Exception as e:
                    log.error("CSV load failed: %s", e)

        if leads_changed:   # also while a game runs: its stop time stays, later games move
            plans = apply_leads(plans, settings["stream_lead_min"], settings["record_lead_min"])
            log_upcoming(plans, now, UPCOMING_LIST_COUNT)

        # -------------------------
        # Update Game_List_Today
        # -------------------------
        if csv_reloaded_this_loop or last_sent_game_list_today is None:
            today_value = build_game_list_today_value(plans, now.date())
            # Always resend here (not just on change): Companion can lose this value on its
            # own restart, and comparing only against our own cache can't detect that drift.
            if companion_set_custom_var(COMPANION_VAR_GAME_LIST_TODAY, today_value):
                last_sent_game_list_today = today_value

        # -------------------------
        # Companion flags
        # -------------------------
        stream_auto, record_auto, companion_ok, companion_err = companion_get_flags_and_health()
        if (companion_ok, companion_err) != last_companion:
            last_companion = (companion_ok, companion_err)
            if companion_ok:
                log.info("Companion connection: OK")
            else:
                log.warning("Companion connection: NOT OK (%s)", companion_err)

        mode = auto_mode(stream_auto, record_auto)
        if mode != last_mode:
            last_mode = mode
            log.info("AUTO MODE: %s (Stream_Auto=%s Record_Auto=%s)", mode, onoff(stream_auto), onoff(record_auto))

        # -------------------------
        # Streams and recording
        # -------------------------
        try:
            ctl.tick(plans, now, bool(stream_auto), bool(record_auto))
        except Exception:
            log.exception("Loop failed, next try in the next loop")

        # -------------------------
        # Status snapshot (for the status web page)
        # -------------------------
        status_store.update({
            "now": fmt_dt(now),
            "process_started": fmt_dt(process_start),
            "last_loop_at": fmt_dt(now),

            "hub_connected": ctl.hub_ok,
            "hub_err": ctl.hub_err,
            "hub_url": HUB_URL,
            "engines": {n: dict(e) for n, e in ctl.engines.items()},
            "is_recording": ctl.recording,
            "record_file": ctl.record_file,

            "companion_connected": companion_ok,
            "companion_err": companion_err,
            "companion_ip": COMPANION_IP,
            "companion_port": COMPANION_PORT,
            "stream_auto": bool(stream_auto),
            "record_auto": bool(record_auto),
            "auto_mode": mode,

            "api_connected": _last_api_ok,
            "api_err": _last_api_err,

            "games": [
                {**g, "start": fmt_dt(g["start"]), "stop": fmt_dt(g["stop"])}
                for g in sorted(ctl.games.values(), key=lambda g: g["start"])
            ],

            "upcoming_plans": [
                plan_to_status_dict(p, now) for p in upcoming_plans(plans, now, UPCOMING_LIST_COUNT)
            ],

            "csv_path": str(plan_file),
            "csv_rows_loaded": len(plans),
            "csv_rows_skipped": last_csv_skipped,
            "csv_last_reload": fmt_dt(datetime.fromtimestamp(last_csv_reload, tz=tz)) if last_csv_reload else None,
            "csv_last_reload_reason": last_csv_reload_reason,

            "game_status_cache": dict(ctl.game_status),
            "game_list_today": last_sent_game_list_today,

            "config": {
                "lead_minutes": settings["stream_lead_min"],
                "record_lead_minutes": settings["record_lead_min"],
                "duration_minutes": DURATION_MINUTES,
                "main_loop_seconds": MAIN_LOOP_SECONDS,
                "csv_reload_idle_every_seconds": CSV_RELOAD_IDLE_EVERY_SECONDS,
                "game_status_check_every_seconds": GAME_STATUS_CHECK_EVERY_SECONDS,
            },
        })

        time.sleep(loop_pause(plans, datetime.now(tz=tz), WAITING_LOOP_SECONDS if ctl.waiting else MAIN_LOOP_SECONDS))


if __name__ == "__main__":
    main()
