"""python3 -m unittest test_light_api   (runs against a fake eibPort, no light is switched)"""
import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import hardau_light
import light_api


class FakeEib(BaseHTTPRequestHandler):
    sent, states, follow, refuse = [], {}, True, False

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/webif/SecurityModule":
            out = b'<r><login loginId="L1"/></r>'
        elif "getGaState" in self.path:
            out = json.dumps({"states": [{"address": a, "value": "%02x" % FakeEib.states.get(a, 0)}
                                         for a in json.loads(body)["ga"]]}).encode()
        else:
            m = json.loads(body)[0]
            if m["channel"] == "/service/switch":
                FakeEib.sent.append((m["data"]["addr"], m["data"]["value"]))
                if FakeEib.follow and not FakeEib.refuse:
                    for c in hardau_light.COMMANDS.values():
                        FakeEib.states[hardau_light.ga_to_int(c[2])] = int(
                            hardau_light.ga_to_int(c[0]) == m["data"]["addr"])
            ok = not (FakeEib.refuse and m["channel"] == "/service/switch")
            out = json.dumps([{"id": m["id"], "successful": ok, "clientId": "C1"}]).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


def serve(handler):
    s = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{s.server_port}"


class Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        hardau_light.HOST = cls.eib = serve(FakeEib)
        cls.api = serve(light_api.Handler)

    def setUp(self):
        hardau_light.HOST = self.eib
        FakeEib.sent, FakeEib.states, FakeEib.follow, FakeEib.refuse = [], {}, True, False
        light_api._cache = (0.0, None)

    def call(self, path, body=None, ctype="application/json", method=None):
        r = urllib.request.Request(self.api + path, body, {"Content-Type": ctype}, method=method)
        try:
            with urllib.request.urlopen(r) as a:
                return a.status, json.load(a)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def test_every_command_sends_only_its_address(self):
        for name, addr in (("training", 8214), ("tv", 8212), ("wettkampf", 8213), ("aus", 8202)):
            FakeEib.sent = []
            self.assertEqual(self.call("/light/" + name, b"{}"), (200, {"command": name, "confirmed": True}))
            self.assertEqual(FakeEib.sent, [(addr, "01")])
            self.assertEqual(self.call("/light/status")[1]["active"], name)

    def test_empty_body(self):
        self.assertEqual(self.call("/light/tv", b"")[0], 200)

    def test_nothing_is_sent(self):
        self.assertEqual(self.call("/light/status")[0], 200)
        self.assertEqual(self.call("/light/training")[0], 405)
        self.assertEqual(self.call("/light/aus", b'{"dry_run": true}')[1]["address"], "4/0/10")
        self.assertEqual(self.call("/light/aus", b"{}", "text/plain")[0], 415)
        for body in (b"[]", b"x", b'{"dry_run": "true"}', b'{"dryrun": true}'):
            self.assertEqual(self.call("/light/aus", body)[0], 400)
        self.assertEqual(self.call("/light/status", b"{}")[0], 404)
        self.assertEqual(self.call("/light/other", b"{}")[0], 404)
        self.assertEqual(FakeEib.sent, [])

    def test_not_confirmed(self):
        FakeEib.follow = False
        self.assertEqual(self.call("/light/tv", b"{}")[0], 504)

    def test_refused_and_unreachable(self):
        FakeEib.refuse = True
        self.assertEqual(self.call("/light/tv", b"{}")[0], 502)
        hardau_light.HOST = "http://127.0.0.1:1"
        self.assertEqual(self.call("/light/tv", b"{}")[0], 502)
        self.assertEqual(self.call("/light/status")[0], 502)


if __name__ == "__main__":
    unittest.main()
