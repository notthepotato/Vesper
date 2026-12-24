"""Talking to VESPER on the deck: a microphone, a speaker, and small models that run on the Pi (voice.sh sets it up).

  push to talk   the V key on the CYBERDECK page (POST /voice) opens the microphone for one question
  wake word      "Hey Vesper", if VESPER_WAKE_WORD is on; only then is the microphone open all the time

Sound never leaves the deck: the wake word, speech-to-text (Moonshine) and the voice (Piper) all run here, through
sherpa-onnx. Only the text of your question goes on, the same way as if you had typed it. Nothing is recorded to disk.

One thread owns the microphone and speaker, so it never listens to itself.
"""

from __future__ import annotations

import asyncio
import collections
import difflib
import logging
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterator

from .config import Settings

log = logging.getLogger("vesper.voice")

RATE = 16000
CHUNK = 512                 # samples; what the speech detector wants, 32 ms
START_WAIT_S = 6.0          # give up if you say nothing
END_SILENCE_S = 0.8         # you've finished
PIECE_S = 6.5               # the speech model returns nothing at all for much more than 8 s, so longer goes in pieces
MAX_SPEECH_S = 20.0
LEAD_S = 0.35               # sound kept from before speech was noticed, so the first word isn't clipped
TAIL_S = 0.3               # silence kept after the last word: with too much of it, the speech model returns nothing
WAKE_LEAD_S = 1.6           # ...and enough to hear the whole wake phrase
ASK_TIMEOUT_S = 180.0
MAX_FOLLOW_UPS = 3

STT_DIR = "sherpa-onnx-moonshine-base-en-quantized-2026-02-27"
KWS_DIR = "sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01"
VAD_FILE = "silero_vad.onnx"


class VoiceError(Exception):
    """Voice can't work right now: no microphone, models missing..."""


# ---- words -------------------------------------------------------------------------------

def _close(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio()


def _bones(word: str) -> str:
    """Consonants only: they survive mishearing better ('tread in' and 'trident' are trdn and trdnt)."""
    return re.sub(r"[^a-z0-9]|(?<!^)[aeiouy]", "", word.lower())


def strip_wake(text: str, name: str) -> str:
    """'Hey Vesper, what time is it?' -> 'what time is it?', also when the name was misheard a little."""
    m = re.match(r"\s*(?:(?:hey|hay|hi|ok|okay|a)\b[\s,.!]*)?([\w']+)[\s,.!?]*(.*)$", text, re.I | re.S)
    if m and _close(m.group(1), name) >= 0.6:
        return m.group(2).strip()
    return text.strip()


def tidy(text: str, printers: list[str]) -> str:
    """Fix the words speech-to-text doesn't expect: 'mesh' and your printers' names."""
    text = re.sub(r"\b((?:on|over|via|to)\s+the|new|any)\s+(?:mash|mish|mess|match|mashed|m[ae]sh-?(?:h?am|um|ama))\b", r"\1 mesh", text, flags=re.I)
    for pattern, new in _MISHEARD:
        text = pattern.sub(new, text)
    if re.search(r"\bprint(?:s|er|ing)?\b|\bdoing\b", text, re.I) and not any(p in text.lower() for p in printers):
        for m in re.finditer(r"\bthe\s+(\w+(?:[\s-]\w+)?)", text, re.I):
            for heard in (m.group(1), m.group(1).split()[0]):
                best = max(printers, key=lambda p: _close(_bones(heard), _bones(p)), default="")
                if best and heard[:1].lower() == best[:1] and len(heard) >= 4 and _close(_bones(heard), _bones(best)) >= 0.75:
                    text = text[: m.start(1)] + best + text[m.start(1) + len(heard):]
                    return snap(text, printers)
    return snap(text, printers)


# Everyday questions, for snapping to when speech-to-text gets one nearly right. Only things that are harmless to
# get wrong: nothing here changes anything.
USUAL = ["what time is it", "what day is it", "what's the weather", "any new mesh messages", "who's on the mesh",
         "did my mesh message go through", "how are my printers", "what are my reminders", "what's on my calendar today",
         "what's on my calendar tomorrow", "what do I have today", "what do I have tomorrow", "what's my next event",
         "how's the deck doing", "what do you remember", "how long is left on the timer", "what are my timers",
         "what's on my shopping list", "what's on my to-do list"]
_SOUNDS = [(r"[^a-z ]", ""), (r"\bkn", "n"), (r"wh", "w"), (r"ph", "f"), (r"th", "t"), (r"ck|c(?![eih])|q", "k"), (r"dg|j", "g"),
           (r"[cz]", "s"), (r"d\b", "t"), (r"(?<=\w)[aeiouy]+", "a"), (r"\b[aeiouy]+", "a"), (r"h", ""), (r" ", ""), (r"(.)\1+", r"\1")]


def _sounds(text: str) -> str:
    """Roughly how it sounds, so 'to marry' and 'tomorrow' come out alike."""
    text = text.lower()
    for pattern, new in _SOUNDS:
        text = re.sub(pattern, new, text)
    return text


# Words speech-to-text wouldn't invent: if one was heard and the usual question lacks it, it's a different question.
_KEEP = re.compile(r"\b(?:(?:mon|tues|wednes|thurs|fri|satur|sun)day|today|tonight|tomorrow|yesterday|week|month|day|moon|did|desk|dog)\b", re.I)


def snap(text: str, printers: list[str]) -> str:
    """The usual question this almost certainly was, or the text as it is."""
    heard = _sounds(text)
    usual = USUAL + [f"how's the {p} doing" for p in printers]
    if any(_close(text.rstrip(".?!"), u) > 0.97 for u in usual):
        return text
    ranked = sorted(((_close(heard, _sounds(u)), u) for u in usual), reverse=True)
    (best, phrase), second = ranked[0], ranked[1][0]
    # long enough to be sure, clearly closer to one than to any other, and about as long as what was heard
    if len(heard) >= 7 and best >= 0.88 and best - second >= 0.05 and abs(len(heard) - len(_sounds(phrase))) <= 2 \
            and all(w.lower() in phrase for w in _KEEP.findall(text)):
        return phrase[0].upper() + phrase[1:] + "?"
    return text


# the first word of a command is the one most often clipped
_MISHEARD = [(re.compile(p, re.I), new) for p, new in (
    (r"^(?:an?|and|at|had)\s+(?!(?:what|when|who|how|is|are|do|does|did|the)\b)(?=.+\b(?:to|in|on)\s+my\s+calendar\b)", "Add "),
    (r"^(add\b.+?)\s+(?:in|and)\s+my\s+calendar\b", r"\1 to my calendar"),
    (r"^(?:cancer|hansel|pansil|handsel|council|counsel|canceled|answer)\s+(?=(?:the\s+print|reminder)\b)", "Cancel "),
    (r"^(?:we\s+see|we\s+zoom|(?:please\s+)?re?\s*zoom|presume|resumed)\s+(?=the\s+print\b)", "Resume "),
    (r"^(?:pulse|pours|paws|pass|pulls|post)\s+(?=the\s+print(?:\s+[oi]n\b|\W*$))", "Pause "),
    (r"^(remind\s+me)\s+(?:of|a|and)\s+(?=\d)", r"\1 at "),
    (r"\breminder\s+(?:to|too)\b[.!]?$", "reminder 2"),
    (r"^(?:till|told|tail|hell|sell)\s+(?=.+\bmesh\b)", "Tell "),
    (r"^(?:replying|reply\s+(?:in|and|under))\s+(?:on\s+)?(?=the\s+mesh\b)", "Reply on "),
)]


def speakable(text: str) -> list[str]:
    """Sentences to speak one at a time, so the first one starts while the rest are still being made."""
    text = re.sub(r"https?://\S+", "a link", text)
    text = re.sub(r"[*_`#>|~]+", "", text).replace("°F", " degrees").replace("°C", " degrees Celsius")
    text = "".join(ch if ch.isprintable() and ord(ch) < 0x2190 else " " for ch in text)     # no emoji or arrows
    parts = re.split(r"(?<=[.!?;])\s+", " ".join(text.split()))
    return [p for p in parts if re.search(r"\w", p)]


# ---- sound -------------------------------------------------------------------------------

def _cards(tool: str) -> list[tuple[str, str]]:
    """(device, description) for each sound card with a microphone (arecord) or a speaker (aplay)."""
    try:
        out = subprocess.run([tool, "-l"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    found = []
    for m in re.finditer(r"^card \d+: (\S+) \[(.*?)\], device (\d+): (.*)$", out, re.M):
        found.append((f"plughw:CARD={m.group(1)},DEV={m.group(3)}", f"{m.group(2)} {m.group(4)}"))
    return found


def pick_devices(mic: str = "", speaker: str = "") -> tuple[str, str]:
    """The microphone and speaker to use. Prefers one USB device that does both, then headphones, then HDMI."""
    if not mic:
        mics = _cards("arecord")
        if not mics:
            raise VoiceError("no microphone found; plug one in (USB)")
        mic = next((d for d, desc in mics if "usb" in desc.lower()), mics[0][0])
    if not speaker:
        outs = _cards("aplay")
        if not outs:
            raise VoiceError("no speaker found")
        card = mic.split(",")[0]
        speaker = next((d for d, _ in outs if d.split(",")[0] == card),
                       next((d for d, desc in outs if "usb" in desc.lower()),
                            next((d for d, desc in outs if "hdmi" not in desc.lower()), outs[0][0])))
    return mic, speaker


class Sound:
    """arecord and aplay. They're on every Raspberry Pi OS and need no Python audio library."""

    def __init__(self, mic: str = "", speaker: str = ""):
        self._mic, self._speaker = mic, speaker
        self._player: subprocess.Popen | None = None
        self.stopped = threading.Event()

    def listen(self) -> Iterator[Any]:
        """Microphone chunks of CHUNK samples, until the caller stops."""
        import numpy as np
        mic, _ = pick_devices(self._mic, self._speaker or "-")
        p = subprocess.Popen(["arecord", "-q", "-D", mic, "-f", "S16_LE", "-r", str(RATE), "-c", "1", "-t", "raw"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            while True:
                raw = p.stdout.read(CHUNK * 2)
                if len(raw) < CHUNK * 2:
                    err = p.stderr.read().decode("utf-8", "replace").strip().splitlines()
                    raise VoiceError(f"the microphone stopped ({err[-1] if err else 'unplugged?'})")
                yield np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        finally:
            p.kill()
            p.wait()
            p.stdout.close()
            p.stderr.close()

    def play(self, samples: Any, rate: int) -> None:
        """Blocks until it has been played, or stop() is called."""
        import numpy as np
        if self.stopped.is_set():
            return
        _, speaker = pick_devices(self._mic or "-", self._speaker)
        data = (np.clip(np.asarray(samples, dtype=np.float32), -1, 1) * 32767).astype(np.int16).tobytes()
        p = self._player = subprocess.Popen(
            ["aplay", "-q", "-D", speaker, "-f", "S16_LE", "-r", str(rate), "-c", "1", "-t", "raw"],
            stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            _, err = p.communicate(data, timeout=len(data) / 2 / rate + 10)
            if p.returncode > 0 and not self.stopped.is_set():
                raise VoiceError(f"the speaker didn't work ({err.decode('utf-8', 'replace').strip()[-120:]})")
        except (subprocess.TimeoutExpired, BrokenPipeError):
            p.kill()
            p.wait()
        finally:
            self._player = None

    def beep(self, up: bool = True) -> None:
        import numpy as np
        t = np.arange(int(0.11 * 22050)) / 22050
        tone = np.sin(2 * np.pi * (880 if up else 587) * t) * np.minimum(1, np.minimum(t, t[::-1]) / 0.01) * 0.25
        self.play(tone, 22050)

    def stop(self) -> None:
        self.stopped.set()
        p = self._player
        if p is not None:
            p.kill()


def in_pieces(audio: Any) -> list[Any]:
    """Cuts long speech at its quietest moments, so no piece is longer than PIECE_S and few words get split."""
    import numpy as np
    out, most, step = [], int(PIECE_S * RATE), RATE // 50
    while len(audio) > most:
        first = most // 2
        rows = np.asarray(audio[first:most][: (most - first) // step * step]).reshape(-1, step)
        loud = np.convolve((rows ** 2).mean(axis=1), np.ones(7) / 7, mode="valid")       # over 0.14 s: a gap, not a consonant
        cut = first + (int(loud.argmin()) + 3) * step
        out.append(audio[:cut])
        audio = audio[cut:]
    return [*out, audio]


# ---- models --------------------------------------------------------------------------------

class Models:
    """sherpa-onnx: is someone speaking, the wake word, speech to text, text to speech."""

    def __init__(self, folder: Path, voice: str, wake: str | None):
        import numpy as np
        import sherpa_onnx as so
        self._np, self._so, self.folder = np, so, folder
        voice_dir = folder / f"vits-piper-{voice}"
        for need in (folder / VAD_FILE, folder / STT_DIR / "tokens.txt", voice_dir / f"{voice}.onnx"):
            if not need.is_file():
                raise VoiceError(f"{need.name} is missing; run: bash voice.sh")
        stt = folder / STT_DIR
        self._stt = so.OfflineRecognizer.from_moonshine_v2(
            encoder=str(stt / "encoder_model.ort"), decoder=str(stt / "decoder_model_merged.ort"),
            tokens=str(stt / "tokens.txt"), num_threads=3)
        self._tts = so.OfflineTts(so.OfflineTtsConfig(model=so.OfflineTtsModelConfig(
            vits=so.OfflineTtsVitsModelConfig(model=str(voice_dir / f"{voice}.onnx"), lexicon="",
                                              tokens=str(voice_dir / "tokens.txt"), data_dir=str(voice_dir / "espeak-ng-data")),
            num_threads=3)))
        self._kws = self._load_wake(wake) if wake else None

    def _load_wake(self, phrase: str):
        import sentencepiece
        d = self.folder / KWS_DIR
        if not (d / "bpe.model").is_file():
            raise VoiceError(f"{KWS_DIR} is missing; run: bash voice.sh")
        pieces = sentencepiece.SentencePieceProcessor(str(d / "bpe.model")).encode(phrase.upper(), out_type=str)
        known = {line.rsplit(" ", 1)[0] for line in (d / "tokens.txt").read_text(encoding="utf-8").splitlines()}
        if not pieces or any(p not in known for p in pieces):
            raise VoiceError(f"\"{phrase}\" can't be a wake phrase; use plain English letters")
        kw = self.folder / "wake.txt"
        # Measured on 117 hard clips (accents, echo, noise) and 156 lookalikes ("Hey, best person"): a small boost and
        # a wider search (max_active_paths) found 83 with 1 false alarm. More boost or width finds more, but misfires
        kw.write_text(" ".join(pieces) + " :2.0 #0.02\n", encoding="utf-8")
        name = "{}-epoch-12-avg-2-chunk-16-left-64{}.onnx"
        return self._so.KeywordSpotter(
            tokens=str(d / "tokens.txt"), encoder=str(d / name.format("encoder", ".int8")),
            decoder=str(d / name.format("decoder", "")), joiner=str(d / name.format("joiner", ".int8")),
            keywords_file=str(kw), num_threads=1, max_active_paths=8)

    def wake_stream(self) -> Callable[[Any], bool]:
        """A function to feed microphone chunks to; True when the wake phrase was heard."""
        spotter, stream = self._kws, self._kws.create_stream()

        def heard(chunk: Any) -> bool:
            stream.accept_waveform(RATE, chunk)
            while spotter.is_ready(stream):
                spotter.decode_stream(stream)
                if spotter.get_result(stream):
                    spotter.reset_stream(stream)
                    return True
            return False
        return heard

    def speech_detector(self) -> Callable[[Any], bool]:
        """A function to feed chunks to; True while someone is speaking."""
        so = self._so
        cfg = so.VadModelConfig()
        cfg.silero_vad.model = str(self.folder / VAD_FILE)
        cfg.silero_vad.min_silence_duration = 0.25
        cfg.silero_vad.min_speech_duration = 0.1
        cfg.sample_rate = RATE
        vad = so.VoiceActivityDetector(cfg, buffer_size_in_seconds=30)

        def speaking(chunk: Any) -> bool:
            vad.accept_waveform(chunk)
            while not vad.empty():
                vad.pop()
            return vad.is_speech_detected()
        return speaking

    def transcribe(self, chunks: list[Any]) -> str:
        audio = self._np.concatenate(chunks)
        return " ".join(filter(None, (self._transcribe(a) for a in in_pieces(audio))))

    def _transcribe(self, audio: Any) -> str:
        np = self._np
        s = self._stt.create_stream()
        s.accept_waveform(RATE, np.concatenate([audio, np.zeros(RATE // 2, dtype=np.float32)]))   # it clips the end without this
        self._stt.decode_stream(s)
        return s.result.text.strip()

    def speak(self, sentence: str) -> tuple[Any, int]:
        g = self._tts.generate(sentence, sid=0, speed=1.0)
        return g.samples, g.sample_rate


# ---- the conversation -------------------------------------------------------------------------

class Voice:
    """idle -> listening -> thinking -> speaking, on its own thread."""

    def __init__(self, settings: Settings, ask: Callable[[str], Awaitable[Any]],
                 sound: Sound | None = None, load: Callable[[], Models] | None = None):
        self.s = settings
        self._ask = ask
        self.wake_phrase = f"hey {settings.name}"
        self.sound = sound or Sound(settings.mic, settings.speaker)
        self._load = load or (lambda: Models(settings.models_dir, settings.voice,
                                             self.wake_phrase if settings.wake_word else None))
        self.models: Models | None = None
        self.state = "starting"
        self.error = ""
        self.exchanges: collections.deque[dict[str, Any]] = collections.deque(maxlen=20)   # for the CYBERDECK page
        self._next_id = 1
        self._say: collections.deque[str] = collections.deque(maxlen=5)
        self._go = threading.Event()        # push to talk
        self._poke = threading.Event()      # something to do
        self._quit = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None

    # ---- from the server's side ------------------------------------------------------
    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._thread = threading.Thread(target=self._run, name="voice", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._quit = True
        self.sound.stop()
        self._poke.set()
        if self._thread:
            self._thread.join(timeout=3)

    def listen(self) -> None:
        """Push to talk. While it's talking, this cuts it off and listens; while listening, it cancels."""
        if self.state == "listening":
            self.stop()
            return
        if self.state == "speaking":
            self.sound.stop()
        self._go.set()
        self._poke.set()

    def stop(self) -> None:
        self._go.clear()
        self._say.clear()
        self.sound.stop()

    def announce(self, text: str) -> None:
        """Say something unasked: a reminder, a finished print."""
        if self.models is not None:
            self._say.append(text)
            self._poke.set()

    def status(self) -> dict[str, Any]:
        return {"state": self.state, "wake": self.wake_phrase if self.s.wake_word else None, "error": self.error or None,
                "exchanges": list(self.exchanges)}

    # ---- the thread ---------------------------------------------------------------------
    def _run(self) -> None:
        wait = 5.0
        while not self._quit:
            try:
                if self.models is None:
                    self.models = self._load()
                    log.info("voice ready%s", f", say \"{self.wake_phrase}\"" if self.s.wake_word else "")
                self.state = "idle"
                self._turn()
                self.error, wait = "", 5.0
            except Exception as e:          # unplugged, busy, missing models: say so and try again
                if not isinstance(e, VoiceError):
                    log.exception("voice failed")
                elif str(e) != self.error:
                    log.warning("voice: %s", e)
                self.error = str(e) or type(e).__name__
                self.state = "error"
                self._go.clear()
                self._poke.clear()
                self._poke.wait(wait)       # V tries again right away
                wait = min(wait * 2, 60.0)

    def _turn(self) -> None:
        """Wait for something to do, then do it."""
        woken: list[Any] | None = None
        self.sound.stopped.clear()      # a cancel only counts for the turn it was meant for
        if self.s.wake_word and not (self._go.is_set() or self._say):
            woken = self._wait_for_wake()
        elif not (self._go.is_set() or self._say):
            self._poke.wait()
        self._poke.clear()
        if self._quit:
            return
        if self._say:
            self._speak(self._say.popleft())
        elif woken is not None or self._go.is_set():
            self._go.clear()
            self._converse(woken)

    def _wait_for_wake(self) -> list[Any] | None:
        heard = self.models.wake_stream()
        recent: collections.deque[Any] = collections.deque(maxlen=int(WAKE_LEAD_S * RATE / CHUNK))
        mic = self.sound.listen()
        try:
            for chunk in mic:
                recent.append(chunk)
                if heard(chunk):
                    # keep going on the same recording, so "Hey Vesper, what time is it?" works in one breath
                    return self._record(mic, list(recent))
                if self._quit or self._go.is_set() or self._say:
                    return None
        finally:
            mic.close()
        return None

    def _record(self, mic: Iterator[Any], before: list[Any] | None = None) -> list[Any]:
        """One utterance. Empty if nobody spoke."""
        self.state = "listening"
        speaking = self.models.speech_detector()
        lead = int(LEAD_S * RATE / CHUNK)
        kept = list(before or [])
        spoke = before is not None
        for chunk in kept:
            speaking(chunk)
        quiet = total = 0
        for chunk in mic:
            if self.sound.stopped.is_set() or self._quit:
                return []
            kept.append(chunk)
            total += 1
            if speaking(chunk):
                spoke, quiet = True, 0
            else:
                quiet += 1
            seconds = total * CHUNK / RATE
            if not spoke:
                kept = kept[-lead:]
                if seconds > START_WAIT_S:
                    return []
            elif quiet * CHUNK / RATE > END_SILENCE_S or seconds > MAX_SPEECH_S:
                break
        # the detector itself takes 0.25 s to notice silence, so that much of it isn't in `quiet`
        extra = quiet - int(max(0.0, TAIL_S - 0.25) * RATE / CHUNK)
        return kept[:-extra] if extra > 0 else kept

    def _hear(self) -> str:
        self.sound.beep()
        mic = self.sound.listen()
        try:
            chunks = self._record(mic)
        finally:
            mic.close()
        return self._text(chunks)

    def _text(self, chunks: list[Any]) -> str:
        if not chunks:
            return ""
        self.state = "thinking"
        return tidy(strip_wake(self.models.transcribe(chunks), self.s.name), list(self.s.printers))

    def _converse(self, woken: list[Any] | None) -> None:
        text = self._text(woken) if woken is not None else ""
        for turn in range(1 + MAX_FOLLOW_UPS):
            if not re.search(r"\w", text):
                text = self._hear()
            if not re.search(r"\w", text) or self._quit:
                if not self.sound.stopped.is_set():
                    self.sound.beep(up=False)
                return
            self.state = "thinking"
            future = asyncio.run_coroutine_threadsafe(self._ask(text), self._loop)
            try:
                r = future.result(ASK_TIMEOUT_S)
            except TimeoutError:
                future.cancel()
                self._speak("Sorry, that took too long.")
                return
            self.exchanges.append({"id": self._next_id, "t": time.time(), "you": text, "reply": r.reply, "brain": r.brain,
                                   "seconds": r.seconds, "routed": r.routed, "private": r.private})
            self._next_id += 1
            self._speak(r.reply)
            # "Send to Dave ...? Say yes within a minute." only makes sense if it listens for the yes
            if self.sound.stopped.is_set() or not ("Say yes" in r.reply or r.reply.rstrip().endswith("?")):
                return
            text = ""

    def _speak(self, text: str) -> None:
        self.state = "speaking"
        for sentence in speakable(text):
            if self.sound.stopped.is_set() or self._quit:
                return
            self.sound.play(*self.models.speak(sentence))


def check(settings: Settings) -> None:
    """voice.sh's test: say something, then repeat back what it hears."""
    sound = Sound(settings.mic, settings.speaker)
    mic, speaker = pick_devices(settings.mic, settings.speaker)
    print(f"    microphone {mic}, speaker {speaker}")
    voice = Voice(settings, ask=None, sound=sound)
    voice.models = Models(settings.models_dir, settings.voice, voice.wake_phrase)
    voice._speak("After the beep, say something.")
    text = voice._hear()
    if text:
        print(f"    heard: {text}")
        voice._speak(f"I heard: {text}")
    else:
        print("    heard nothing: check the microphone isn't muted ('alsamixer', F4 for its level)")


if __name__ == "__main__":
    try:
        check(Settings.from_env())
    except VoiceError as e:
        raise SystemExit(f"    {e}")
