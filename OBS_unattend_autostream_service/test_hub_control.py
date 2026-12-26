#!/usr/bin/env python3
"""python3 -m unittest -v test_hub_control    (simulated hub on localhost, nothing real is touched)"""
import json
import logging
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from hub_control import HubClient, HubController

T0 = datetime(2027, 1, 9, 8, 0)


class FakeHub:
    """Same paths, answers and file name rules as the VPH control page."""

    def __init__(self):
        self.st = {n: {"state": "off", "url": None, "key": None} for n in (1, 2)}
        self.rec, self.files, self.calls = None, 0, []
        self.fail, self.lose_answer = set(), set()
        self.streamer_up = self.switcher_up = True
        hub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else {}
                key = f"{self.command} {self.path}"
                if self.command != "GET":
                    hub.calls.append(key)
                if key in hub.fail:
                    code, out = 502, {"detail": f"simulated error {body}"}
                else:
                    code, out = hub.handle(self.command, self.path, body)
                if key in hub.lose_answer:
                    code, out = 504, {"detail": "answer lost"}
                data = json.dumps(out).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            do_GET = do_POST = do_PATCH = _do

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, args=(0.02,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()

    def handle(self, m, path, body):
        p = path.strip("/").split("/")
        if path == "/api/streamer/status":
            if not self.streamer_up:
                return 200, {"reachable": False, "error": "down"}
            return 200, {"reachable": True, "streams": {str(n): {"state": s["state"], "error": None} for n, s in self.st.items()}}
        if path == "/api/switcher/status":
            if not self.switcher_up:
                return 200, {"reachable": False, "recording": False, "error": "down"}
            return 200, {"reachable": True, "recording": bool(self.rec), "record": {"file": self.rec} if self.rec else None}
        if path == "/api/switcher/record/start":
            if not self.rec:
                self.files += 1
                self.rec = f"rec{self.files}.mp4"
            return 200, {"file": self.rec}
        if path == "/api/switcher/record/stop":
            f, self.rec = self.rec, None
            return 200, {"stopped": f}
        if p[:3] == ["api", "streamer", "streams"]:
            s = self.st[int(p[3])]
            if m == "PATCH":
                s.update(body)
                return 200, {"key_set": True}
            s["state"] = "live" if p[4] == "start" else "off"
            return 200, {"started": [int(p[3])], "errors": {}} if p[4] == "start" else {"stopped": [int(p[3])]}
        return 404, {"detail": "?"}

    def keys(self):
        return tuple(s["key"] if s["state"] != "off" else None for s in self.st.values())


def game(name, kickoff_min, duration=180, lead=25, record_lead=None):
    k = T0 + timedelta(minutes=kickoff_min)
    start = k - timedelta(minutes=lead)
    return SimpleNamespace(plan_id=f"{name}|{k.isoformat()}", liga=name, short_title="x", game_id=name, game_start=k,
                           start_time=start, stop_time=start + timedelta(minutes=duration),
                           record_start_time=k - timedelta(minutes=lead if record_lead is None else record_lead),
                           stream_server="rtmps://srv/app", stream_key=f"KEY-{name}")


class Tests(unittest.TestCase):
    def setUp(self):
        self.hub = FakeHub()
        self.addCleanup(self.hub.close)
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.finished = set()
        self.new()

    def new(self):
        self.ctl = HubController(HubClient(self.hub.url), str(Path(self.dir.name) / "state.json"),
                                 lambda gid: "FINISHED" if gid in self.finished else "LIVE", 0)

    def at(self, minute, plans, stream=True, record=True):
        self.ctl.tick(plans, T0 + timedelta(minutes=minute), stream, record)
        return self.hub.keys(), self.hub.rec

    def test_back_to_back_180(self):
        """Real plan: 3 h apart, 180 min. The 2nd starts in the loop in which the 1st stops: engine 1, recorded."""
        a, b = game("A", 60), game("B", 240)
        self.assertEqual(a.stop_time, b.start_time)
        self.assertEqual(self.at(34, [a, b]), ((None, None), None))
        self.assertEqual(self.at(35, [a, b]), (("KEY-A", None), "rec1.mp4"))
        self.assertEqual(self.at(214, [a, b]), (("KEY-A", None), "rec1.mp4"))
        self.assertEqual(self.at(215, [a, b]), (("KEY-B", None), "rec2.mp4"))
        self.assertEqual(self.at(395, [a, b]), ((None, None), None))

    def test_overlap_chain(self):
        """Every game overlaps the next one: engines 1 2 1 2, recorded are the 1st and the 3rd."""
        ps = [game(n, 60 + i * 120) for i, n in enumerate("ABCD")]   # windows of 180 min every 120 min
        self.assertEqual(self.at(35, ps), (("KEY-A", None), "rec1.mp4"))
        self.assertEqual(self.at(155, ps), (("KEY-A", "KEY-B"), "rec1.mp4"))
        self.assertEqual(self.at(215, ps), ((None, "KEY-B"), None))
        self.assertEqual(self.at(216, ps), ((None, "KEY-B"), None))   # B is not recorded late
        self.assertEqual(self.at(275, ps), (("KEY-C", "KEY-B"), "rec2.mp4"))
        self.assertEqual(self.at(335, ps), (("KEY-C", None), "rec2.mp4"))
        self.assertEqual(self.at(395, ps), (("KEY-C", "KEY-D"), "rec2.mp4"))
        self.assertEqual(self.at(455, ps), ((None, "KEY-D"), None))
        self.assertEqual(self.at(575, ps), ((None, None), None))
        self.assertFalse([c for c in self.hub.calls if c.endswith(("/api/streamer/start", "/api/streamer/stop"))])

    def test_separate_start_times(self):
        a = game("A", 60, lead=5, record_lead=0)
        self.assertEqual(self.at(54, [a]), ((None, None), None))
        self.assertEqual(self.at(55, [a]), (("KEY-A", None), None))
        self.assertEqual(self.at(59, [a]), (("KEY-A", None), None))
        self.assertEqual(self.at(60, [a]), (("KEY-A", None), "rec1.mp4"))
        self.assertEqual(self.at(235, [a]), ((None, None), None))
        b = game("B", 460, lead=0, record_lead=10)
        self.assertEqual(self.at(450, [b]), ((None, None), "rec2.mp4"))
        self.assertEqual(self.at(460, [b]), (("KEY-B", None), "rec2.mp4"))

    def test_early_recording_of_the_next_game_waits(self):
        """Back to back, recording before the stream: not an overlap, the 2nd game is recorded once the 1st stops."""
        ps = [game("A", 60, lead=0, record_lead=10), game("B", 240, lead=0, record_lead=10)]
        self.at(50, ps); self.at(60, ps)
        self.assertEqual(self.at(230, ps), (("KEY-A", None), "rec1.mp4"))
        self.assertEqual(self.at(240, ps), (("KEY-B", None), "rec2.mp4"))

    def test_lead_changed_while_running(self):
        self.at(35, [game("A", 60)])
        self.hub.calls.clear()
        self.assertEqual(self.at(56, [game("A", 60, lead=5)]), (("KEY-A", None), "rec1.mp4"))
        self.assertEqual(self.hub.calls, [])

    def test_running_stream_untouched_by_the_next(self):
        ps = [game("A", 60), game("B", 180)]
        self.at(35, ps)
        self.hub.calls.clear()
        self.at(155, ps)
        self.assertFalse([c for c in self.hub.calls if "/streams/1" in c or "record" in c])

    def test_three_at_once_waits(self):
        ps = [game("A", 60), game("B", 70), game("C", 80)]
        self.at(35, ps); self.at(45, ps)
        self.assertEqual(self.at(55, ps)[0], ("KEY-A", "KEY-B"))
        self.assertEqual(self.at(215, ps)[0], ("KEY-C", "KEY-B"))

    def test_finished_stops_early_and_stays_off(self):
        a = game("A", 60)
        self.at(35, [a])
        self.finished.add("A")
        self.assertEqual(self.at(150, [a]), ((None, None), None))
        self.assertEqual(self.at(151, [a]), ((None, None), None))

    def test_manual_stop_is_respected(self):
        a = game("A", 60)
        self.at(35, [a])
        self.hub.st[1]["state"], self.hub.rec = "off", None
        self.assertEqual(self.at(36, [a]), ((None, None), None))
        self.assertEqual(self.at(37, [a]), ((None, None), None))

    def test_manual_engine_and_recording_untouched(self):
        a = game("A", 60)
        self.hub.st[1].update(state="live", key="MANUAL")
        self.hub.rec = "manual.mp4"
        self.assertEqual(self.at(35, [a]), (("MANUAL", "KEY-A"), "manual.mp4"))
        self.assertEqual(self.at(215, [a]), (("MANUAL", None), "manual.mp4"))

    def test_recording_replaced_by_hand_is_not_stopped(self):
        a = game("A", 60)
        self.at(35, [a])
        self.hub.rec = "manual.mp4"
        self.assertEqual(self.at(215, [a])[1], "manual.mp4")

    def test_restart_mid_game(self):
        ps = [game("A", 60), game("B", 180)]
        self.at(35, ps); self.at(155, ps)
        self.new()
        self.hub.calls.clear()
        self.assertEqual(self.at(156, ps), (("KEY-A", "KEY-B"), "rec1.mp4"))
        self.assertEqual(self.hub.calls, [])
        self.new()
        self.assertEqual(self.at(215, []), ((None, "KEY-B"), None))   # stops even if gone from the CSV

    def test_hub_down_then_up(self):
        a, port = game("A", 60), self.hub.url
        self.ctl.hub.base = "http://127.0.0.1:1"
        self.at(35, [a])
        self.assertFalse(self.ctl.hub_ok)
        self.ctl.hub.base = port
        self.assertEqual(self.at(40, [a]), (("KEY-A", None), "rec1.mp4"))

    def test_hub_down_at_stop_time(self):
        a = game("A", 60)
        self.at(35, [a])
        good, self.ctl.hub.base = self.hub.url, "http://127.0.0.1:1"
        self.at(215, [a])
        self.assertFalse(self.ctl.busy(T0 + timedelta(minutes=216)))   # must not block the CSV reload
        self.ctl.hub.base = good
        self.assertEqual(self.at(217, [a]), ((None, None), None))

    def test_failed_start_is_retried(self):
        a = game("A", 60)
        self.hub.fail = {"POST /api/streamer/streams/1/start", "POST /api/switcher/record/start"}
        self.assertEqual(self.at(35, [a]), ((None, None), None))
        self.hub.fail = set()
        self.assertEqual(self.at(36, [a]), (("KEY-A", None), "rec1.mp4"))

    def test_lost_answer_does_not_start_twice(self):
        a = game("A", 60)
        self.hub.lose_answer = {"POST /api/streamer/streams/1/start", "POST /api/switcher/record/start"}
        self.at(35, [a])
        self.hub.lose_answer = set()
        self.assertEqual(self.at(36, [a]), (("KEY-A", None), "rec1.mp4"))
        self.assertEqual(self.at(215, [a]), ((None, None), None))

    def test_failed_stop_is_retried(self):
        a = game("A", 60)
        self.at(35, [a])
        self.hub.fail = {"POST /api/streamer/streams/1/stop", "POST /api/switcher/record/stop"}
        self.assertEqual(self.at(215, [a]), (("KEY-A", None), "rec1.mp4"))
        self.hub.fail = set()
        self.assertEqual(self.at(216, [a]), ((None, None), None))

    def test_containers_off_are_booted(self):
        a = game("A", 60)
        self.hub.streamer_up = self.hub.switcher_up = False
        self.assertEqual(self.at(35, [a]), (("KEY-A", None), "rec1.mp4"))

    def test_flags(self):
        a = game("A", 60)
        self.assertEqual(self.at(35, [a], False, False), ((None, None), None))
        self.assertEqual(self.at(36, [a], False, True), ((None, None), "rec1.mp4"))
        self.assertEqual(self.at(37, [a], True, True), (("KEY-A", None), "rec1.mp4"))
        self.assertEqual(self.at(38, [a], False, False), (("KEY-A", None), "rec1.mp4"))  # as before: off does not stop
        self.assertEqual(self.at(215, [a], False, False), ((None, None), None))

    def test_key_never_logged_or_stored(self):
        a = game("A", 60)
        self.hub.fail = {"PATCH /api/streamer/streams/1"}
        with self.assertLogs("AutoStream", logging.DEBUG) as cm:
            self.at(35, [a])
            self.hub.fail = set()
            self.at(36, [a])
        self.assertIn("***", "\n".join(cm.output))
        self.assertNotIn("KEY-A", "\n".join(cm.output))
        self.assertNotIn("KEY-A", (Path(self.dir.name) / "state.json").read_text())


if __name__ == "__main__":
    unittest.main()
