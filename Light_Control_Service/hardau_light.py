"""Light control for Sporthalle Hardau through the eibPort web visualisation.

Every call opens a new session, does one thing and closes the session again.

  python3 hardau_light.py training          dry run, contacts nothing
  python3 hardau_light.py training --send   really switches the light
  python3 hardau_light.py status            opens a session, only reads states

Only the light commands listed below can be sent. Needs Python 3, no packages.
light_api.py puts the REST API around it.
"""
import argparse
import http.cookiejar
import json
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

HOST = "http://192.168.1.220"
TIMEOUT = 5  # seconds per request

# name: (group address, value, status address, expected status)
COMMANDS = {
    "training": ("4/0/22", 1, "4/0/25", 1),
    "tv": ("4/0/20", 1, "4/0/23", 1),
    "wettkampf": ("4/0/21", 1, "4/0/24", 1),
    "aus": ("4/0/10", 1, "4/0/11", 1),
}


def ga_to_int(address):
    main, middle, sub = (int(part) for part in address.split("/"))
    return main << 11 | middle << 8 | sub


class Session:
    def __init__(self):
        self.http = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )
        self.login_id = None
        self.client_id = None
        self.counter = 0

    def __enter__(self):
        self.login()
        self.connect()
        return self

    def __exit__(self, *exc):
        self.disconnect()

    def _post(self, path, body, content_type):
        headers = {"Content-Type": content_type}
        if self.login_id:
            headers["X-BT-LoginId"] = self.login_id
        request = urllib.request.Request(HOST + path, body, headers)
        with self.http.open(request, timeout=TIMEOUT) as response:
            return response.read()

    def login(self):
        # Same request the web page makes: this project has no password.
        body = urllib.parse.urlencode({"type": "visu", "username": "", "password": ""})
        root = ET.fromstring(
            self._post("/webif/SecurityModule", body.encode(),
                       "application/x-www-form-urlencoded"))
        login = next(root.iter("login"), None)
        if login is None or not login.get("loginId"):
            raise RuntimeError("eibPort gave no session (is a password now set?)")
        self.login_id = login.get("loginId")

    def _bayeux(self, path, message):
        self.counter += 1
        message["id"] = str(self.counter)
        if self.client_id:
            message["clientId"] = self.client_id
        raw = self._post("/webif/BMX" + path, json.dumps([message]).encode(),
                         "application/json;charset=UTF-8")
        for reply in json.loads(raw or b"[]"):
            if reply.get("id") == message["id"] and "successful" in reply:
                if not reply["successful"]:
                    raise RuntimeError(f"eibPort refused: {reply.get('error')}")
                return reply
        raise RuntimeError(f"no confirmation for {message['channel']}")

    def connect(self):
        reply = self._bayeux("/handshake", {
            "channel": "/meta/handshake",
            "version": "1.0",
            "minimumVersion": "1.0",
            "supportedConnectionTypes": ["long-polling"],
        })
        self.client_id = reply["clientId"]

    def disconnect(self):
        if self.client_id:
            try:
                self._bayeux("/disconnect", {"channel": "/meta/disconnect"})
            except Exception:
                pass  # the server drops idle sessions by itself
            self.client_id = None

    def switch(self, address, value):
        self._bayeux("", {
            "channel": "/service/switch",
            "data": {
                "addr": ga_to_int(address),
                "length_id": 1,
                "value": f"{value:02x}",
                "loginId": self.login_id,
            },
        })

    def read(self, addresses):
        wanted = {ga_to_int(a): a for a in addresses}
        raw = self._post("/webif/ComObjectState?action=getGaState",
                         json.dumps({"ga": list(wanted)}).encode(), "application/json")
        states = json.loads(raw).get("states") or []
        return {wanted[s["address"]]: int(s["value"], 16)
                for s in states if s["address"] in wanted}


def read_status():
    """State of every command: 1, 0 or None when the eibPort does not know it."""
    with Session() as session:
        states = session.read([c[2] for c in COMMANDS.values()])
    return {name: states.get(c[2]) for name, c in COMMANDS.items()}


def send(name):
    """Really switches the light. True when the status followed within about 3 s."""
    address, value, status_address, expected = COMMANDS[name]
    with Session() as session:
        session.switch(address, value)
        for _ in range(6):
            time.sleep(0.5)
            if session.read([status_address]).get(status_address) == expected:
                return True
    return False


def main():
    parser = argparse.ArgumentParser(description="Sporthalle Hardau light control")
    parser.add_argument("command", choices=[*COMMANDS, "status"])
    parser.add_argument("--send", action="store_true", help="really switch the light")
    args = parser.parse_args()

    try:
        if args.command == "status":
            for name, state in read_status().items():
                print(f"{name}: {'unknown' if state is None else state}")
            return 0
        address, value, status_address, expected = COMMANDS[args.command]
        if not args.send:
            print(f"DRY RUN: would send {address} = {value}. Add --send to switch.")
            return 0
        if send(args.command):
            print(f"OK: {args.command}")
            return 0
        print(f"SENT, but status {status_address} did not become {expected}")
        return 2
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
