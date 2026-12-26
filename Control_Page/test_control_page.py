#!/usr/bin/env python3
"""python3 -m unittest -v test_control_page    (systemctl is simulated)"""
import http.client
import json
import tempfile
import threading
import unittest
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

import control_page as cp
import host_settings as hs

HDR = {"Content-Type": "application/json"}


class Tests(unittest.TestCase):
    def setUp(self):
        self.cmds, self.code = [], 0

        def run(cmd, timeout=10):
            self.cmds.append(cmd)
            if cmd[0] == "sudo":
                return self.code, "", "simulated" if self.code else ""
            if cmd[0] == "journalctl":
                return 0, 'x "GET /state HTTP/1.1" 200\nRun complete → Added=2 | Existing=17 | StatusSkip=0\n', ""
            return 0, "ActiveState=active\nResult=success\nUnitFileState=disabled\n", ""
        for mod, name in ((cp, "run"), (cp, "fetch"), (cp, "BACKUP_DIR"), (hs, "PLAN_DIR"), (hs, "SETTINGS_FILE")):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        cp.run, cp.fetch = run, lambda url: None
        hs.PLAN_DIR, hs.SETTINGS_FILE = Path(d.name) / "share", Path(d.name) / "host_settings.json"
        hs.PLAN_DIR.mkdir()
        self.csv = hs.PLAN_DIR / "Stream_Planning.csv"
        cp.BACKUP_DIR = Path(d.name) / "backups"
        self.raw = ("Liga;Short_Title;Game_ID;Date;Game_Start;Stream_Server;Stream_Key\r\n"
                    "U18A;A vs B;1;09.01.2099;11:00:00;rtmps://x/y;TOPSECRET\r\n"
                    "Freu;GCZ vs Växjö;2;09.01.2099;14:00:00;;\r\n"
                    "U16A;A vs D;3;10.01.2099;9:00:00;;\r\n").encode()
        self.csv.write_bytes(self.raw)
        cp.collector = cp.Collector()
        srv = ThreadingHTTPServer(("127.0.0.1", 0), cp.Handler)
        threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.port = srv.server_port

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request(method, path, body, headers or {})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r, data

    def sudo(self):
        return [c for c in self.cmds if c[0] == "sudo"]

    def test_paths(self):
        r, _ = self.req("GET", "/control")
        self.assertEqual((r.status, r.getheader("Location")), (307, "/control/"))
        for p in ("/control/", "/"):
            self.assertIn(b"Script Host", self.req("GET", p)[1])
        self.assertEqual(self.req("GET", "/control/../control_page.py")[0].status, 404)

    def test_state_has_no_key(self):
        _, data = self.req("GET", "/control/api/state")
        self.assertNotIn(b"TOPSECRET", data)
        s = json.loads(data)
        self.assertEqual([g["ready"] for g in s["streamdata"]["plan"]["games"]], [True, False, False])
        self.assertEqual(s["streamdata"]["plan"]["default_server"], "rtmps://x/y")
        self.assertEqual(s["streamdata"]["last"], {"added": 2, "existing": 17})

    def test_action(self):
        self.assertEqual(self.req("POST", "/control/api/service/autostream/restart", "{}", HDR)[0].status, 200)
        self.assertEqual(self.sudo(), [["sudo", "-n", "/usr/bin/systemctl", "restart", "auto_stream.service"]])

    def test_refused(self):
        for path, h, code in (("/control/api/service/ssh/stop", HDR, 404), ("/control/api/service/scoreboard/mask", HDR, 404),
                              ("/control/api/service/streamdata/stop", HDR, 404),
                              ("/control/api/service/scoreboard/stop", {"Content-Type": "text/plain"}, 415)):
            self.assertEqual(self.req("POST", path, "{}", h)[0].status, code)
        self.assertEqual(self.sudo(), [])

    def test_failure_is_reported(self):
        self.code = 1
        r, data = self.req("POST", "/control/api/service/scoreboard/start", "{}", HDR)
        self.assertEqual((r.status, json.loads(data)["error"]), (502, "start scoreboard.service failed: simulated"))

    def boot(self, name, body):
        return self.req("POST", f"/control/api/service/{name}/boot", json.dumps(body), HDR)[0].status

    def test_boot_switch(self):
        self.assertEqual(self.boot("autostream", {"enabled": True}), 200)
        self.assertEqual(self.boot("streamdata", {"enabled": False}), 200)
        self.assertEqual([c[3:] for c in self.sudo()], [["enable", "auto_stream.service"],
                                                        ["disable", "--now", "update-streamdata.timer"]])
        self.assertEqual(self.boot("autostream", {"enabled": "no"}), 404)
        self.assertEqual(self.boot("ssh", {"enabled": False}), 404)
        self.assertEqual(len(self.sudo()), 2)

    def save(self, **kw):
        body = {"file": "Stream_Planning.csv", "game_id": "2", "start": "2099-01-09T14:00:00", "server": "rtmps://srv/app", "key": "NEW-KEY_1", **kw}
        r, data = self.req("POST", "/control/api/plan/key", json.dumps(body), HDR)
        return r.status, data

    def test_save_key_changes_one_row_only(self):
        code, data = self.save()
        self.assertEqual(code, 200)
        self.assertNotIn(b"NEW-KEY_1", data)
        self.assertEqual(self.csv.read_bytes(), self.raw.replace("14:00:00;;".encode(), b"14:00:00;rtmps://srv/app;NEW-KEY_1"))
        self.assertEqual([f.read_bytes() for f in cp.BACKUP_DIR.iterdir()], [self.raw])
        self.assertTrue(json.loads(data)["streamdata"]["plan"]["games"][1]["ready"])
        self.assertEqual([f.name for f in hs.PLAN_DIR.iterdir()], ["Stream_Planning.csv"])

    def test_save_key_refused(self):
        for kw, code in (({"key": "a;b;c"}, 400), ({"key": "line\nbreak"}, 400), ({"key": ""}, 400), ({"key": 5}, 400),
                         ({"server": "http://x"}, 400), ({"server": "rtmps://x;y"}, 400),
                         ({"game_id": "99"}, 409), ({"start": "2099-01-09T15:00:00"}, 409),
                         ({"game_id": "1", "start": "2099-01-09T11:00:00"}, 409)):
            self.assertEqual(self.save(**kw)[0], code, kw)
        self.assertEqual(self.csv.read_bytes(), self.raw)

    def test_replace_key(self):
        self.assertEqual(self.save(game_id="1", start="2099-01-09T11:00:00", replace=True)[0], 200)
        self.assertNotIn(b"TOPSECRET", self.csv.read_bytes())

    def test_plan_with_bom_and_no_last_newline(self):
        self.csv.write_bytes(b"\xef\xbb\xbf" + self.raw.rstrip())
        self.assertEqual(self.save(game_id="3", start="2099-01-10T09:00:00")[0], 200)
        self.assertEqual(self.csv.read_bytes(),
                         b"\xef\xbb\xbf" + self.raw.rstrip()[:-2] + b";rtmps://srv/app;NEW-KEY_1")

    def test_key_not_in_log(self):
        with self.assertLogs("ControlPage") as cm:
            self.save()
        self.assertNotIn("NEW-KEY_1", "".join(cm.output))

    def post(self, path, body):
        r, data = self.req("POST", "/control/api/" + path, json.dumps(body), HDR)
        return r.status, json.loads(data)

    def test_delete_past(self):
        head, *rows = self.raw.splitlines(True)
        old = [b"U16A;Old 1;7;01.10.2020;10:00:00;rtmps://x/y;K1\r\n", b"U16A;Old 2;8;02.10.2020;10:00:00;;\r\n"]
        self.csv.write_bytes(b"".join([head, old[0], rows[0], old[1], *rows[1:]]))
        s = json.loads(self.req("GET", "/control/api/state")[1])
        past = [{"game_id": g["game_id"], "start": g["start"]} for g in s["streamdata"]["plan"]["past"]]
        self.assertEqual([g["game_id"] for g in past], ["8", "7"])
        self.assertEqual(self.post("plan/delete", {"file": "Stream_Planning.csv", "games": past[:1]})[0], 200)
        self.assertEqual(self.csv.read_bytes(), b"".join([head, old[0], *rows]))
        self.assertEqual(self.post("plan/delete", {"file": "Stream_Planning.csv", "games": past})[0], 409)  # list is outdated
        self.assertEqual(self.post("plan/delete", {"file": "Stream_Planning.csv", "games": past[1:]})[0], 200)
        self.assertEqual(self.csv.read_bytes(), self.raw)
        self.assertEqual(len(list(cp.BACKUP_DIR.iterdir())), 2)

    def test_coming_games_cannot_be_deleted(self):
        coming = {"game_id": "2", "start": "2099-01-09T14:00:00"}
        for games, code in (([coming], 409), ([], 409), (None, 400), ([{"game_id": "2"}], 400), ([{"game_id": "2", "start": "x"}], 400)):
            self.assertEqual(self.post("plan/delete", {"file": "Stream_Planning.csv", "games": games})[0], code, games)
        self.assertEqual(self.csv.read_bytes(), self.raw)

    def test_game_running_now_is_not_past(self):
        now = datetime(2027, 1, 9, 13, 0)
        self.assertFalse(cp.is_past("2027-01-09T10:00:00", now))
        self.assertTrue(cp.is_past("2027-01-09T09:59:00", now))

    def test_select_file(self):
        cup = hs.PLAN_DIR / "Cup.csv"
        cup.write_bytes(self.raw.replace(b"Stream_Server", b"Stream_URL").replace(b"U18A", b"HU13"))
        (hs.PLAN_DIR / "Streamkey.csv").write_text("game_id,streamKey\n1,x\n")
        code, s = self.post("settings", {"plan_file": "Cup.csv"})
        self.assertEqual((code, s["streamdata"]["plan"]["file"], s["streamdata"]["plan"]["files"]),
                         (200, "Cup.csv", ["Cup.csv", "Stream_Planning.csv"]))
        self.assertEqual(s["streamdata"]["plan"]["games"][0]["liga"], "HU13")
        self.assertEqual(self.save()[0], 409)                      # dialog was opened for the other file
        self.assertEqual(self.save(file="Cup.csv")[0], 200)
        self.assertEqual(self.csv.read_bytes(), self.raw)
        for name, c in (("Streamkey.csv", 409), ("Missing.csv", 409), ("../host_settings.csv", 400), ("..\\x.csv", 400), ("/etc/passwd", 400)):
            self.assertEqual(self.post("settings", {"plan_file": name})[0], c, name)
        self.assertEqual(hs.load()["plan_file"], "Cup.csv")

    def test_duration(self):
        for good in (1, 97, 210, 1440):
            code, s = self.post("settings", {"duration_min": good})
            self.assertEqual((code, s["settings"]["duration_min"]), (200, good))
        for bad in (0, -5, 1441, 90.5, "90", None, True):
            code, s = self.post("settings", {"duration_min": bad})
            self.assertEqual(code, 400, bad)
            self.assertIn("whole number", s["error"])
        now = datetime(2027, 1, 9, 13, 30)
        hs.save(duration_min=60)
        self.assertTrue(cp.is_past("2027-01-09T10:00:00", now))
        hs.save(duration_min=240)
        self.assertFalse(cp.is_past("2027-01-09T10:00:00", now))   # may still be streaming

    def test_start_settings(self):
        code, s = self.post("settings", {"stream_lead_min": 5})
        self.assertEqual((code, s["settings"]["stream_lead_min"], s["settings"]["record_lead_min"]), (200, 5, 15))
        for bad in ({"stream_lead_min": 7}, {"stream_lead_min": 25}, {"stream_lead_min": "5"}, {"stream_lead_min": True}, {"other": 1}, {}):
            self.assertEqual(self.post("settings", bad)[0], 400, bad)
        hs.SETTINGS_FILE.write_text("broken")
        self.assertEqual(hs.load(), hs.DEFAULTS)

    def test_log_without_polling_lines(self):
        self.assertNotIn(b"GET /state", self.req("GET", "/control/api/log/scoreboard")[1])


if __name__ == "__main__":
    unittest.main()
