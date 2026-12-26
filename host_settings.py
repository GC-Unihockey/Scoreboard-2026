#!/usr/bin/env python3
"""Settings shared by the control page, auto stream and the stream key generator.

Changed on the control page, kept in host_settings.json (not in git). A missing or broken
value falls back to its default, so a service never stops because of this file.
"""
import json
import os
from pathlib import Path

SETTINGS_FILE = Path(__file__).resolve().parent / "host_settings.json"
PLAN_DIR = Path("/mnt/One_Drive/01_GC_Streaming_Sharing")
DEFAULTS = {
    "plan_file": "Stream_Planning.csv",   # file name inside PLAN_DIR
    "stream_lead_min": 15,                # stream starts this long before the game
    "record_lead_min": 15,                # recording starts this long before the game
    "duration_min": 180,                  # stream and recording stop this long after the stream start
}
LEADS = (0, 5, 10, 15)
MAX_DURATION = 1440


def valid(name, value):
    if name == "plan_file":
        return (isinstance(value, str) and value.lower().endswith(".csv") and value == os.path.basename(value)
                and "\\" not in value and not value.startswith("."))
    if name == "duration_min":
        return type(value) is int and 1 <= value <= MAX_DURATION
    return name in DEFAULTS and type(value) is int and value in LEADS


def load():
    try:
        raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    return {k: raw[k] if k in raw and valid(k, raw[k]) else d for k, d in DEFAULTS.items()}


def save(**changes):
    for k, v in changes.items():
        if not valid(k, v):
            raise ValueError(f"{k}: value not allowed")
    new = {**load(), **changes}
    tmp = SETTINGS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(new, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, SETTINGS_FILE)
    return new


def plan_path(settings=None):
    return PLAN_DIR / (settings or load())["plan_file"]


def is_plan(path):
    """Only files with the plan's columns can be used (Streamkey.csv for example has others)."""
    try:
        with open(path, encoding="utf-8-sig") as f:
            head = [c.strip().lower() for c in f.readline().split(";")]
    except (OSError, UnicodeDecodeError):
        return False
    return len(head) >= 7 and head[0] in ("liga", "league") and head[2] == "game_id"


def plan_files():
    return sorted((p.name for p in PLAN_DIR.glob("*.csv") if valid("plan_file", p.name) and is_plan(p)), key=str.lower)
