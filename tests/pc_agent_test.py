"""Tests the app that runs on the PC, on this machine, against a pretend deck. Windows and Linux.

    python tests/pc_agent_test.py            (add --desktop to really open and close an app; CI does on Windows)
"""

import base64
import hmac
import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.environ["VESPER_PC_DIR"] = tempfile.mkdtemp()
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "pc"))
import vesper_pc as pc  # noqa: E402

KEY = "k" * 43
PASS = 0
ON = {"paused": False, "commands": True}


def check(cond, label):
    global PASS
    if not cond:
        raise AssertionError(label)
    PASS += 1
    print(f"  ok  {label}", flush=True)


def wait_for(cond, seconds=10):
    end = time.time() + seconds
    while time.time() < end and not cond():
        time.sleep(.05)
    return cond()


def code(urls, key=KEY):
    return "VPC1." + base64.urlsafe_b64encode(json.dumps({"u": urls, "k": key}).encode()).decode().rstrip("=")


def settings():
    check(pc.read_code(f"  {code(['http://a.local:1'])[:30]}\n{code(['http://a.local:1'])[30:]} ") == (["http://a.local:1"], KEY),
          "a pairing code survives being pasted across two lines")
    for bad in ("", "hello", "VPC1.", code(["http://a"])[:-20], code(["file:///etc/passwd"]), code(["http://a"], "short"), code([])):
        try:
            pc.read_code(bad)
        except ValueError:
            continue
        check(False, f"bad code taken: {bad!r}")
    check(True, "broken pairing codes are turned away")
    check(not pc.load_settings()["commands"], "commands are off until you allow them")
    pc.save_settings({"urls": ["http://a"], "key": KEY, "commands": True, "paused": False})
    check(pc.load_settings()["commands"], "settings are kept")
    pc.settings_file().write_text('{"urls": 5, "commands": "yes", "key":')
    check(pc.load_settings()["commands"] is False, "damaged settings mean commands off")


def matching():
    names = ["Discord", "Google Chrome", "Uninstall Discord Helper", "Visual Studio Code", "Visual Studio Installer", "Notepad",
             "Notepad++", "OrcaSlicer", "Steam", "Calculator", "File Explorer"]
    for said, want in {"discord": "Discord", "chrome": "Google Chrome", "visual studio code": "Visual Studio Code", "orca slicer": "OrcaSlicer",
                       "calculater": "Calculator", "notepad": "Notepad", "explorer": "File Explorer", "pod bay doors": None,
                       "door": None, "": None, "!!!": None}.items():
        check(pc.best_match(said, names) == want, f"{said!r} is {want}")


def jobs(desktop):
    def run(action, target="", s=ON):
        return pc.act({"id": 1, "action": action, "target": target}, s)

    r = run("status")
    check(r["ok"] and "Memory is" in r["say"], f"status: {r['say']}")
    r = run("run", "echo hello")
    check(r["ok"] and r["out"] == "hello", f"runs a command: {r}")
    r = run("run", 'echo "two  words" \'and "quotes"\'')
    check(r["ok"] and "two  words" in r["out"] and 'and "quotes"' in r["out"], f"quotes arrive as typed: {r['out']!r}")
    r = run("run", "Get-Item C:\\nope" if pc.WINDOWS else "ls /nope")
    check(not r["ok"] and "nope" in r["out"] and "CLIXML" not in r["out"], f"a failure says so: {r}")
    r = run("run", "cmd /c exit 7" if pc.WINDOWS else "exit 7")
    check(not r["ok"] and "7" in r["say"], f"exit codes come through: {r['say']}")
    check(run("run", "echo é✓")["out"] == "é✓", "accents and symbols survive")
    was, pc.RUN_WAIT_S = pc.RUN_WAIT_S, 1
    mark = Path(tempfile.mkdtemp()) / "done"
    t = time.time()
    r = run("run", f"Start-Sleep 4; Set-Content '{mark}' ok" if pc.WINDOWS else f"sleep 4; echo ok > '{mark}'")
    check(r["ok"] and "still running" in r["say"] and time.time() - t < 3.5, "a long command doesn't hold things up")
    check(wait_for(mark.exists, 15), "and it's left to finish")
    pc.RUN_WAIT_S = was

    off = {"paused": False, "commands": False}
    mark2 = mark.with_name("no")
    check(not run("run", f"echo x > '{mark2}'", off)["ok"] and not mark2.exists(), "no commands unless they're allowed here")
    check(not run("status", s={"paused": True, "commands": True})["ok"], "paused means nothing at all")
    for action, target in (("format", ""), ("volume", "11; calc"), ("volume", "101"), ("media", "x"), ("open", ""), ("", "")):
        check(not run(action, target)["ok"], f"doesn't do {action or 'nothing'} {target}")
    check(not run("open", "pod bay doors")["ok"], "an app that isn't there")
    check(not run("close", "pod bay doors")["ok"], "nothing to close")
    if desktop:
        r = run("open", "notepad")
        print("     ", r["say"])
        check(r["ok"], "opens Notepad from the Start menu")
        seen = "if (Get-Process notepad -ErrorAction SilentlyContinue | ? { $_.MainWindowHandle -ne 0 }) { 'yes' }"
        check(wait_for(lambda: run("run", seen)["out"] == "yes", 40), "Notepad is really open")
        r = run("close", "Notepad")
        check(r["ok"], f"closes it: {r['say']}")
        check(wait_for(lambda: run("run", seen)["out"] != "yes", 20), "Notepad is really closed")
        for how in ("up", "down", "mute", "30"):
            check(run("volume", how)["ok"], f"volume {how}")
        check(run("media", "play")["ok"], "play/pause")


def link():
    deck = {"key": KEY, "send": [], "got": [], "tamper": False, "replay": None, "polls": 0, "token": "start"}

    class Deck(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            deck["polls"] += 1
            if not hmac.compare_digest(pc.sign(deck["key"], b"pc", raw), self.headers["X-Vesper-Sign"]):
                self.send_error(403)
                return
            nonce = raw[:16]
            body = json.loads(pc.scramble(KEY, b"pc", nonce, raw[16:]))
            if body["token"] != deck["token"]:
                self.reply(nonce, {"took": False, "do": [], "next": deck["token"]})
                return
            deck["token"] = os.urandom(8).hex()
            deck["got"] += body["results"]
            self.reply(nonce, {"took": True, "do": [deck["send"].pop(0)] if deck["send"] else [], "next": deck["token"]})

        def reply(self, asked, answer):
            out = asked + pc.scramble(KEY, b"deck", asked, json.dumps(answer).encode())
            seal = pc.sign(KEY, b"deck", asked, out)
            if deck["tamper"]:
                out = out[:-1] + bytes([out[-1] ^ 1])
            if deck["replay"]:
                out, seal = deck["replay"]
            deck["last"] = (out, seal)
            time.sleep(.05)
            self.send_response(200)
            self.send_header("X-Vesper-Sign", seal)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Deck)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    told = []
    os.environ["HTTP_PROXY"] = os.environ["http_proxy"] = "http://127.0.0.1:9"
    s = {"urls": ["http://127.0.0.1:9", f"http://127.0.0.1:{server.server_port}"], "key": KEY, **ON}
    client = pc.Link(s, lambda kind, text: told.append((kind, text)))
    client.start()
    deck["send"].append({"id": 5, "action": "run", "target": "echo hi"})
    check(wait_for(lambda: deck["got"], 20), "finds the deck at its second address, without a proxy, and reports back")
    check(deck["got"][0]["id"] == 5 and deck["got"][0]["out"] == "hi", "with the right answer")
    check(("log", "run echo hi: Done. It said:") in told, "and the window lists what was done")
    deck["token"] = "restarted"
    deck["send"].append({"id": 6, "action": "run", "target": "echo again"})
    check(wait_for(lambda: len(deck["got"]) == 2), "a restarted deck picks up where it left off")
    time.sleep(.3)
    check(len(deck["got"]) == 2, "each result is reported once")

    old = deck["last"]
    deck["got"].clear()
    deck["tamper"] = True
    check(wait_for(lambda: told[-1][1].startswith("Something answered")), "an answer changed on the way is ignored")
    deck["tamper"], deck["replay"] = False, old
    n = len(told)
    time.sleep(6)
    check(not deck["got"] and not any(k == "log" for k, _ in told[n:]), "so is an old one played again")
    deck["replay"] = None
    check(wait_for(lambda: told[-1][1] == "Connected to VESPER", 25), "and it carries on with the real one")
    deck["key"] = "other" * 9
    check(wait_for(lambda: "pairing code" in told[-1][1], 25), "a wrong code says so")
    client.stop.set()
    server.shutdown()


if __name__ == "__main__":
    settings()
    matching()
    jobs("--desktop" in sys.argv)
    link()
    print(f"\nAll {PASS} checks passed.")
