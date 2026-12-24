"""Offline test of the voice loop with a pretend microphone, speaker and models. The real models aren't needed.

    .venv/bin/python tests/voice_test.py
"""

import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.update({"VESPER_TOKEN": "t" * 40, "VESPER_DATA_DIR": tempfile.mkdtemp(), "VESPER_VOICE": "on",
                   "VESPER_LOCAL_MODEL": "x:4B", "VESPER_BRAIN": "local", "CLAUDE_CODE_OAUTH_TOKEN": "fake"})

import vesper.voice as v  # noqa: E402
from vesper.config import Settings  # noqa: E402
from vesper.router import Router  # noqa: E402
from vesper.server import create_app  # noqa: E402

PASS = 0
AUTH = {"Authorization": "Bearer " + "t" * 40}


def check(cond, label):
    global PASS
    if not cond:
        raise AssertionError(label)
    PASS += 1
    print(f"  ok  {label}")


class FakeSound(v.Sound):
    """A microphone that hears `words`, one utterance per opening, and a speaker that notes what it's given."""

    def __init__(self):
        super().__init__()
        self.words = []
        self.log = []
        self.open = 0
        self.broken = ""

    def listen(self):
        if self.broken:
            raise v.VoiceError(self.broken)
        self.open += 1
        try:
            for _ in range(3):
                yield ""
            if self.words:
                w = self.words.pop(0)
                for _ in range(5):
                    yield w
            while True:
                time.sleep(0.0002)
                yield ""
        finally:
            self.open -= 1

    def play(self, samples, rate):
        if not self.stopped.is_set():
            assert self.open == 0, "the microphone was open while speaking"
            self.log.append(samples)

    def beep(self, up=True):
        self.play("beep" if up else "boop", 0)


class FakeModels:
    def wake_stream(self):
        return lambda chunk: chunk.lower().startswith("hey vesper")

    def speech_detector(self):
        return bool

    def transcribe(self, chunks):
        return next((c for c in chunks if c), "")

    def speak(self, sentence):
        return sentence, 1


def test_words():
    print("words")
    check(v.strip_wake("Hey Vesper, what time is it?", "Vesper") == "what time is it?", "wake phrase removed")
    check(v.strip_wake("Hey, Vespa. Any mesh messages?", "Vesper") == "Any mesh messages?", "...also when misheard")
    check(v.strip_wake("What time is it?", "Vesper") == "What time is it?", "...only when it's there")
    check(v.strip_wake("Hey Vesper.", "Vesper") == "", "just the name")
    check(v.tidy("Tell Dave on the mash I'm late", []) == "Tell Dave on the mesh I'm late", "'mash' is the mesh")
    check(v.tidy("Cancel the print on the tread in.", ["trident"]) == "Cancel the print on the trident.", "printer names")
    for heard, meant in (("What do I have to marry?", "What do I have tomorrow?"), ("Cancer reminder too.", "Cancel reminder 2"),
                         ("We see the print on the tried in", "Resume the print on the trident"),
                         ("A dentist in my calendar Friday at 3", "Add dentist to my calendar Friday at 3")):
        check(v.tidy(heard, ["trident"]) == meant, f"{heard!r} is {meant!r}")
    for said in ("What do I have on Monday?", "What did I have today?", "What day is it tomorrow?", "And what's in my calendar tomorrow?",
                 "What's on my calendar Thursday?", "What time is it in Tokyo?", "Who's on the moon?", "What do you recommend?",
                 "Don't cancel the print", "Remind me to answer reminder two", "Pass the print to Dave", "Yes", "No", "Tell Dave on the mesh what day is it"):
        check(v.tidy(said, ["trident"]) == said, f"{said!r} is left alone")
    check(v.tidy("How's the weather doing", ["trident"]) == "How's the weather doing", "other words left alone")
    check(v.speakable("It's **72°F**. See https://x.y/z ☕! 3.5 left") == ["It's 72 degrees.", "See a link !", "3.5 left"],
          "made speakable, a sentence at a time")


def test_devices():
    print("devices")
    real = v._cards
    usb = ("plughw:CARD=Jabra,DEV=0", "Jabra USB Audio")
    hdmi = ("plughw:CARD=vc4hdmi,DEV=0", "vc4-hdmi")
    jack = ("plughw:CARD=DAC,DEV=0", "DAC")
    try:
        v._cards = lambda tool: {"arecord": [usb], "aplay": [hdmi, usb]}[tool]
        check(v.pick_devices() == (usb[0], usb[0]), "a USB speakerphone does both")
        v._cards = lambda tool: {"arecord": [usb], "aplay": [hdmi, jack]}[tool]
        check(v.pick_devices() == (usb[0], jack[0]), "a real speaker before HDMI")
        check(v.pick_devices("a", "b") == ("a", "b"), "your own choice wins")
        v._cards = lambda tool: []
        try:
            v.pick_devices()
            said = ""
        except v.VoiceError as e:
            said = str(e)
        check("no microphone" in said, "no microphone: says so")
    finally:
        v._cards = real


def until(cond, label, t=5.0):
    end = time.time() + t
    while not cond():
        if time.time() > end:
            raise AssertionError("timed out: " + label)
        time.sleep(0.005)
    check(True, label)


def voice_app(wake):
    os.environ["VESPER_WAKE_WORD"] = str(wake).lower()
    r = Router(Settings.from_env())
    r.voice.sound = FakeSound()
    r.voice._load = FakeModels
    return r, r.voice, r.voice.sound


def test_push_to_talk():
    print("push to talk")
    from starlette.testclient import TestClient
    r, voice, sound = voice_app(False)
    with TestClient(create_app(r.s, r)) as c:
        until(lambda: voice.state == "idle", "ready")
        check(sound.open == 0, "the microphone is closed until you press V")
        check(c.post("/voice", json={"action": "listen"}).status_code == 401, "/voice needs the token")
        check(c.post("/voice", json={"action": "dance"}, headers=AUTH).status_code == 400, "unknown action")
        sound.words = ["What time is it?"]
        c.post("/voice", json={"action": "listen"}, headers=AUTH)
        until(lambda: voice.exchanges and voice.state == "idle", "one question, one answer")
        ex = c.get("/status", headers=AUTH).json()["voice"]["exchanges"][-1]
        check(ex["you"] == "What time is it?" and ex["reply"].startswith("It's ") and ex["brain"] == "instant",
              "/status has it for the deck")
        check(sound.log[0] == "beep" and sound.log[1] == ex["reply"] and sound.open == 0,
              "beep, then the answer, microphone closed")

        r.mesh.update({"connected": True, "me": 1, "nodes": [{"num": 2, "long": "Dave", "heard": time.time()}]})
        sound.words, sound.log = ["Tell Dave on the mash on my way", "Yes."], []
        voice.listen()
        until(lambda: r.mesh.update({"same": True})["send"], "a question back: it listens for the yes")
        out = r.mesh._out[0]
        r.mesh.update({"same": True, "results": [{"id": out.id, "ok": True}]})
        until(lambda: sound.log[-1] == "Sent to Dave." and voice.state == "idle", "...and sends")

        sound.log = []
        keep, v.START_WAIT_S = v.START_WAIT_S, 0.3
        voice.listen()
        until(lambda: sound.log == ["beep", "boop"] and voice.state == "idle", "silence: gives up")
        v.START_WAIT_S = 1000.0
        voice.listen()
        until(lambda: voice.state == "listening", "listening")
        voice.listen()
        until(lambda: voice.state == "idle", "V again cancels")
        v.START_WAIT_S = keep

        sound.log = []
        r.alerts.add(time.time() - 1, "stretch")
        until(lambda: sound.log == ["Reminder: stretch"], "reminders are spoken", 8)
        r._speak_alert("mesh", "Mesh from X: hi")
        r._speak_alert("printer", "trident finished printing.")
        until(lambda: sound.log == ["Reminder: stretch", "trident finished printing."],
              "...but never other people's mesh messages")

        sound.broken = "no microphone found; plug one in (USB)"
        voice.listen()
        until(lambda: voice.state == "error" and "no microphone" in voice.status()["error"], "microphone missing: says so")
        check(c.post("/ask", json={"text": "what time is it"}, headers=AUTH).status_code == 200, "...and the rest still works")
        sound.broken, sound.words, n = "", ["What day is it?"], len(voice.exchanges)
        voice.listen()
        until(lambda: len(voice.exchanges) == n + 1 and not voice.error, "plugged in again, V works right away")
    check(not voice._thread.is_alive(), "stops with the server")


def test_wake_word():
    print("wake word")
    from starlette.testclient import TestClient
    r, voice, sound = voice_app(True)
    sound.words = ["nothing to see here", "Hey Vesper, what time is it?"]
    with TestClient(create_app(r.s, r)):
        until(lambda: sound.open == 1, "the microphone is open")
        voice.announce("Poke.")                         # closes and reopens the microphone, for the next words
        until(lambda: voice.exchanges, "'Hey Vesper, ...' in one breath")
        check(voice.exchanges[0]["you"] == "what time is it?", "only what followed the name")
        until(lambda: sound.open == 1 and voice.state == "idle", "listening for the name again")
        sound.words = ["Hey Vesper.", "What day is it?"]
        voice.announce("Poke.")
        until(lambda: len(voice.exchanges) == 2, "'Hey Vesper' alone, then the question")
        check(voice.exchanges[1]["you"] == "What day is it?" and "beep" in sound.log, "...after a beep")
        sound.words = ["What time is it?"]
        voice.listen()
        until(lambda: len(voice.exchanges) == 3, "V works too")
        voice.listen()
        until(lambda: voice.state == "listening", "listening")
        voice.stop()
        until(lambda: voice.state == "idle" and sound.open == 1, "cancelled")
        sound.words = ["Hey Vesper, what day is it?"]
        voice.announce("Poke.")
        until(lambda: len(voice.exchanges) == 4, "the wake word works in one breath after a cancel")
    check(sound.open == 0, "the microphone is closed at the end")


def test_pieces():
    print("long speech")
    import numpy as np
    rate = v.RATE
    noise = np.random.default_rng(1).normal(0, 0.2, 15 * rate).astype(np.float32)
    for at in (5.0, 9.5):                               # two short breaths
        noise[int(at * rate): int((at + 0.3) * rate)] = 0
    pieces = v.in_pieces(noise)
    check(all(len(p) <= v.PIECE_S * rate for p in pieces) and np.array_equal(np.concatenate(pieces), noise), "nothing lost, no piece too long")
    cut = len(pieces[0]) / rate
    check(5.0 <= cut <= 5.3 and len(pieces) == 3, "cut in the breaths")
    check(len(v.in_pieces(noise[: 3 * rate])) == 1 and len(v.in_pieces(np.zeros(20 * rate, np.float32))) >= 3, "short speech stays whole; silence is fine")


def test_off():
    print("off")
    from starlette.testclient import TestClient
    os.environ["VESPER_VOICE"] = "off"
    r = Router(Settings.from_env())
    with TestClient(create_app(r.s, r)) as c:
        check(r.voice is None and c.post("/voice", json={"action": "listen"}, headers=AUTH).status_code == 404,
              "voice off: 404")
        check(asyncio.run(r.status())["voice"] is None, "...and null in /status")


if __name__ == "__main__":
    test_words()
    test_devices()
    test_push_to_talk()
    test_wake_word()
    test_pieces()
    test_off()
    print(f"\nAll {PASS} checks passed.")
