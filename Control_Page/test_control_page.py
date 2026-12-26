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
        old = cp.run, cp.fetch, cp.CSV_PATH
        self.addCleanup(lambda: (setattr(cp, "run", old[0]), setattr(cp, "fetch", old[1]), setattr(cp, "CSV_PATH", old[2])))
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        cp.run, cp.fetch, cp.CSV_PATH = run, lambda url: None, str(Path(d.name) / "plan.csv")
        Path(cp.CSV_PATH).write_text("Liga;Short_Title;Game_ID;Date;Game_Start;Stream_Server;Stream_Key\n"
                                     "U18A;A vs B;1;09.01.2099;11:00:00;rtmps://x/y;TOPSECRET\n"
                                     "U21A;A vs C;2;09.01.2099;14:00:00;;\n", encoding="utf-8")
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
        self.assertEqual([g["ready"] for g in s["streamdata"]["plan"]["games"]], [True, False])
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
        self.assertEqual((r.status, json.loads(data)["error"]), (502, "start failed: simulated"))

    def test_log_without_polling_lines(self):
        self.assertNotIn(b"GET /state", self.req("GET", "/control/api/log/scoreboard")[1])


if __name__ == "__main__":
    unittest.main()
