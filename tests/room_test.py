"""The room sensor, with a pretend detector and a pretend clock, and room.sh against a real little web server.

    .venv/bin/python tests/room_test.py
"""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TZ = ZoneInfo("America/New_York")
os.environ.update({"VESPER_TOKEN": "t" * 40, "VESPER_DATA_DIR": tempfile.mkdtemp(), "VESPER_TIMEZONE": str(TZ),
                   "VESPER_SENSOR": "humandetector.test/", "VESPER_SENSOR_PASSWORD": "pw", "VESPER_GREET": "on",
                   "VESPER_LOCAL_MODEL": "fake", "CLAUDE_CODE_OAUTH_TOKEN": "fake"})

from vesper.brain import Reply  # noqa: E402
from vesper.config import Settings, _hours  # noqa: E402
from vesper.room import Room  # noqa: E402
from vesper.router import Router  # noqa: E402

PASS = 0


def check(cond, label):
    global PASS
    if not cond:
        raise AssertionError(label)
    PASS += 1
    print(f"  ok  {label}")


class World:
    """A detector whose people and clock the test moves."""

    def __init__(self, hour=12):
        self.t = datetime(2026, 3, 4, hour, 0, tzinfo=TZ).timestamp()
        self.visits = []        # [start, end or None, people]
        self.down = False
        self.radar = True
        self.reply = None
        self.asked = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.serve))
        self.said = []

    def serve(self, request):
        self.asked.append(request)
        if self.down:
            raise httpx.ConnectError("no")
        if self.reply is not None:
            return self.reply
        return httpx.Response(200, json={
            "present": bool(self.visits and self.visits[0][1] is None), "radar": {"ok": self.radar},
            "history": [{"time": "", "ago": int(self.t - a), "duration": int((b or self.t) - a), "closest": 100, "people": n,
                         "ongoing": b is None} for a, b, n in self.visits[:20]]})

    def room(self, settings):
        r = Room(settings, clock=lambda: self.t)
        r.say = self.said.append
        return r

    def enter(self, people=1):
        self.visits.insert(0, [self.t, None, people])

    def leave(self):
        self.visits[0][1] = self.t

    async def go(self, room, seconds):
        end = self.t + seconds
        while self.t < end:
            self.t += 3
            await room.check(self.client)


async def main():
    s = Settings.from_env()
    check(s.sensor_url == "http://humandetector.test" and "pw" not in repr(s).replace("pw_", ""), "address tidied, password not printed")
    check(_hours("9-23", (8, 22)) == (9, 23) and _hours("junk", (8, 22)) == (8, 22) and _hours("99-3", (8, 22)) == (8, 22), "hours")

    w = World()
    room = w.room(s)
    check("can't tell" in room.answer("is anyone in my room?"), "says when it doesn't know yet")
    await w.go(room, 3)
    check(w.asked[0].url == "http://humandetector.test/api/status" and w.asked[0].headers["Authorization"].startswith("Basic ")
          and w.asked[0].method == "GET", "only reads the status page, with the password")
    check("nobody's been there" in room.answer("is anyone here?"), "nobody yet")
    w.enter(2)
    await w.go(room, 3)
    check(room.answer("Is there anyone in the room?").startswith("Yes, up to 2 people in the room. Since 12:0"), room.answer("is anyone home"))
    check(room.answer("is my room empty?").startswith("No, up to 2"), "empty? no")
    check(not w.said, "no hello for someone it hasn't seen leave for long")
    await w.go(room, 600)
    w.leave()
    await w.go(room, 300)
    check(room.answer("is somebody in here right now").endswith("The last time was 5 minutes ago."), room.answer("is anyone here"))
    check("5 minutes ago" in room.answer("when was someone last in my room?"), "when was someone last in my room")
    w.enter()
    await w.go(room, 6)
    check(not w.said, "five minutes out: no hello")
    check(room.answer("has anyone been in my room today?") == "Yes, 2 times today, most recently at 12:15 PM, and before that at 12:00 PM.",
          room.answer("has anyone been in my room today?"))
    for text in ("is anyone good at chess", "how many people are in france", "is the shopping list empty", "has anyone been to mars",
                 "when was the last ice age", "is anyone in the room where it happens"):
        check(room.answer(text) is None, f"not about the room: {text}")
    for text in ("did anyone come into my room", "did someone go in my room today", "when was the last time someone was in my room",
                 "when was anyone here last", "how many people are in the room", "is the bedroom empty"):
        check(room.answer(text) is not None, text)

    # what you missed
    w.leave()
    room.alert("reminder", "Reminder: too soon.")
    await w.go(room, 30)
    room.alert("reminder", "Reminder: still might be there.")
    check(not room._missed, "someone sitting still for half a minute isn't out")
    await w.go(room, 120)
    room.alert("reminder", "Reminder: check the print.")
    room.alert("calendar", "Coming up: dentist.")
    await w.go(room, 1200)
    room.alert("printer", "trident finished printing.")
    await w.go(room, 60)
    check(not w.said, "nothing said to an empty room")
    w.enter()
    await w.go(room, 3)
    check(w.said == ["Welcome back. While you were out: Reminder: check the print, 21 minutes ago. trident finished printing, 1 minute ago."],
          f"said on the way in: {w.said}")
    await w.go(room, 60)
    check(len(w.said) == 1, "once")

    # at night
    w = World(hour=1)
    room = w.room(s)
    w.enter()
    await w.go(room, 60)
    w.leave()
    await w.go(room, 1800)
    room.alert("reminder", "Reminder: trash.")
    w.enter()
    await w.go(room, 60)
    check(not w.said, "quiet when you walk in at night")
    w.t = datetime(2026, 3, 4, 7, 59, 50, tzinfo=TZ).timestamp()
    await w.go(room, 60)
    check(len(w.said) == 1 and w.said[0].startswith("While you were out: Reminder: trash"), f"and in the morning you hear it, without a late hello: {w.said}")

    # trouble
    w = World()
    room = w.room(s)
    w.enter()
    await w.go(room, 60)
    w.leave()
    await w.go(room, 60)
    w.down = True
    await w.go(room, 1200)
    room.alert("reminder", "Reminder: x")
    check(not room._missed and "can't reach it" in room.answer("is anyone here"), "offline: it doesn't guess")
    w.down = False
    w.enter()
    await w.go(room, 6)
    check(not w.said, "no hello right after being offline: they may never have left")
    w.radar = False
    await w.go(room, 3)
    check("radar isn't answering" in room.answer("is anyone here") and room.status()["present"] is None, "radar unplugged")
    w.radar = True
    for reply, why in ((httpx.Response(401), "password"), (httpx.Response(403), "own name"), (httpx.Response(200, text="<html>"), "isn't"), (httpx.Response(200, json=[1]), "isn't"),
                       (httpx.Response(200, json={"present": True}), "isn't"), (httpx.Response(200, json={"present": True, "radar": {"ok": True}, "history": [{}]}), "isn't"),
                       (httpx.Response(302, headers={"Location": "http://evil.test"}), "oddly"), (httpx.Response(200, content=b"x" * 40000), "oddly")):
        w.reply = reply
        await room.check(w.client)
        check(why in room.error, f"{reply.status_code}: {room.error}")
    check(all(r.url.host == "humandetector.test" for r in w.asked), "never sent anywhere else")
    w.reply = httpx.Response(401)
    await room.check(w.client)
    check(room.wait == 300, "a password it turned down isn't tried again for minutes")
    for _ in range(6):
        await room.check(w.client)
    check(room.wait == 3600 and "didn't take the password" in room.answer("is anyone here"), "then hours, and it says why")
    w.down = True
    await room.check(w.client)
    check(room.wait == 3600, "going offline in between doesn't start it guessing again")
    w.down, w.reply = False, httpx.Response(403)
    await room.check(w.client)
    check("own name or IP" in room.error, "wrong name")
    w.reply = None
    await room.check(w.client)
    check(room.known and room.wait == 3, "and it recovers")
    import dataclasses
    bare = w.room(dataclasses.replace(s, sensor_password=""))
    w.reply = httpx.Response(401)
    await bare.check(w.client)
    check("needs its password now" in bare.error and "Authorization" not in w.asked[-1].headers and bare.wait == 20, "no password set: says where it is")
    w.reply = None

    # inside VESPER
    router = Router(s)
    w2 = World()
    w2.enter()
    router.room._clock = lambda: w2.t
    await w2.go(router.room, 6)
    seen = []

    async def claude(text, new_conversation=False, context=""):
        seen.append(context + text)
        return Reply(reply="Claude.", session_id="c", new_conversation=False, cost_usd=0, seconds=0)
    router.claude.ask = claude
    r = await router.ask("is anyone in my room?")
    check(r.brain == "instant" and r.reply.startswith("Yes, someone"), "answered without a model")
    await router.ask("ask claude how are you")
    check("Yes, someone" not in seen[-1] and "room sensor" in seen[-1], "Claude isn't told who's in the room")
    check("Yes, someone" not in json.dumps(router.local.history), "nor is the local model")
    st = await router.status()
    check(st["room"] == {"online": True, "error": None, "present": True, "greet": True}, "status")
    off = Room(Settings(token="t" * 40))
    check("room.sh" in off.answer("is anyone in my room") and off.status() is None, "not set up: says how to")
    await asyncio.wait_for(off.run(), 1)
    script()
    print(f"\nAll {PASS} checks passed.")


def script():
    mode = {"password": "", "body": {"present": False, "radar": {"ok": True}, "history": []}}

    class Detector(BaseHTTPRequestHandler):
        def do_GET(self):
            import base64
            want = "Basic " + base64.b64encode(b"admin:" + mode["password"].encode()).decode()
            code = 401 if mode["password"] and self.headers.get("Authorization") != want else 200
            out = json.dumps(mode["body"]).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Detector)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    d = Path(tempfile.mkdtemp())
    shutil.copy(ROOT / "room.sh", d)
    env = d / ".env"
    env.write_text("VESPER_TOKEN=abc\nVESPER_VOICE=on\nVESPER_SENSOR=\n")
    env.chmod(0o600)
    where = f"127.0.0.1:{server.server_port}"

    def run(*args, typed=""):
        r = subprocess.run(["bash", str(d / "room.sh"), *args], input=typed, capture_output=True, text=True, timeout=30)
        return r.returncode, r.stdout + r.stderr
    code, out = run(where, typed="y\n")
    check(code == 0 and f"VESPER_SENSOR=http://{where}\n" in env.read_text() and "VESPER_GREET=on" in env.read_text(), "room.sh sets it up")
    check(env.stat().st_mode & 0o777 == 0o600 and "VESPER_TOKEN=abc" in env.read_text(), "and leaves the rest of the settings alone")
    mode["password"] = r"a|b&c\1 $x"
    code, out = run(typed=mode["password"] + "\nn\n")
    check(code == 0 and f"VESPER_SENSOR_PASSWORD={mode['password']}\n" in env.read_text() and mode["password"] not in out, "with a password full of symbols")
    code, out = run(typed="")
    check(code == 0, "running it again remembers the password")
    before = env.read_text()
    mode["password"] = "other"
    check(run(typed="wrong\n")[0] == 1 and env.read_text() == before, "a wrong password changes nothing")
    mode.update(password="", body={"hello": 1})
    check("isn't a Human Detector" in run()[1], "something else at that address")
    server.shutdown()
    server.server_close()
    check("Nothing answered" in run()[1] and env.read_text() == before, "nothing there")
    check(run("off")[0] == 0 and "\nVESPER_SENSOR=\n" in "\n" + env.read_text(), "off")
    check(not list(d.glob(".env.*")), "no copies left behind")


asyncio.run(main())
