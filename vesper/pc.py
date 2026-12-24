"""Your PC, as VESPER sees it.

A small app on the PC (pc/vesper_pc.py) connects out to the deck and waits for something to do, so the PC opens no
port and nothing passes through anyone else's server. Both directions are encrypted and signed with VESPER_PC_KEY,
which never crosses the network: without it nobody can read along, pose as the deck or pose as the PC. Nothing can be
played back either: each question must carry the single-use token from the answer before it, and each answer is signed
together with the question it belongs to. No clocks involved, because a Pi that starts without internet has a wrong one.

What can go wrong is kept behind your "yes" (see router.py): shutting down, restarting, closing an app, and running
a command, which you're shown word for word first. A model can only ever ask for those, never do them, and it can't use
the PC at all unless you just mentioned it, or once it has read something from the web (see `refusal`). What a command
prints comes straight to you: no model sees it, so it can't end up at Claude.
"""

from __future__ import annotations

import asyncio
import hashlib
import collections
import hmac
import ipaddress
import json
import logging
import re
import secrets
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import store

log = logging.getLogger("vesper.pc")

POLL_S = 4.0            # how long the PC's question is held open; also how soon a changed tick box gets here
QUIET_S = 12.0          # no question open and none for this long: the PC is off or asleep
WAIT_S = 10.0           # for an ordinary action
RUN_WAIT_S = 30.0       # for a command (the PC stops waiting for it after 20)
MAX_COMMAND = 500
NONCE = 16
MAX_OUTPUT = 600        # it may be read out loud

NOW = {"lock", "sleep", "open", "volume", "media", "status", "abort"}
ASK_FIRST = {"close", "shutdown", "restart", "run"}


class PCError(Exception):
    """Something to say out loud."""


@dataclass
class Job:
    action: str
    target: str = ""


@dataclass
class _Queued:
    id: int
    job: Job
    taken: bool = False
    result: asyncio.Future = field(default_factory=lambda: asyncio.get_running_loop().create_future())


def sign(key: str, *parts: bytes) -> str:
    return hmac.new(key.encode(), b"\n".join(parts), hashlib.sha256).hexdigest()


def scramble(key: str, label: bytes, nonce: bytes, data: bytes) -> bytes:
    """Encrypts or decrypts: a keystream of HMAC-SHA256(nonce, counter) under a key of its own, used once per nonce."""
    own = hmac.new(key.encode(), b"encrypt " + label, hashlib.sha256).digest()
    stream = b"".join(hmac.new(own, nonce + i.to_bytes(4, "big"), hashlib.sha256).digest() for i in range(len(data) // 32 + 1))
    return bytes(a ^ b for a, b in zip(data, stream))


def clean(value: Any, limit: int, lines: bool = False) -> str:
    s = "".join(ch if ch.isprintable() or (lines and ch == "\n") else " " for ch in str(value or ""))
    s = s.strip()
    return s if len(s) <= limit else s[:limit].rstrip() + "..."


def on_tailscale(interface: Path = Path("/sys/class/net/tailscale0")) -> bool:
    return interface.exists()


def is_near(host: str, forwarded: bool, tailscale: bool) -> bool:
    """On the deck itself, or over Tailscale, which is encrypted. Plain Wi-Fi isn't, so a password
    overheard there must not be enough to run commands on your PC. Tailscale's addresses only count while it's running:
    it then drops packets that fake them, and some internet providers use the same range."""
    if forwarded:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if ip.is_loopback:
        return True
    return tailscale and ip in ipaddress.ip_network("100.64.0.0/10" if ip.version == 4 else "fd7a:115c:a1e0::/48")


def looks_like_address(text: str) -> bool:
    return bool(re.fullmatch(r"(?:https?://)?(?:[\w-]+\.)+[a-z]{2,}(?::\d+)?(?:/\S*)?", text, re.I))


class PCHub:
    def __init__(self, key: str, data_dir: Path, arp: Path = Path("/proc/net/arp")):
        self.key = key
        self.draft: Job | None = None       # set by the pc_control tool; the router turns it into a question
        self.mentioned = True               # the current request is about the PC
        self.tainted = False                # text from the web is in the current conversation
        self.near = True                    # where the current request came from; see is_near
        self.name = ""
        self.system = ""
        self.commands = False
        self.paused = False
        self._seen = 0.0
        self._polls = 0
        self._latest = 0
        self._tokens: collections.deque[str] = collections.deque(maxlen=8)
        self._jobs: list[_Queued] = []
        self._next_id = int(time.time() * 1000)     # so an id is never used twice, even after a restart
        self._wake = asyncio.Event()
        self._arp = arp
        self._file = data_dir / "pc.json"
        self._mac = str(store.load(self._file, lambda d: d["mac"]) or "") if key else ""

    # ---- the PC's side ---------------------------------------------------------

    @property
    def online(self) -> bool:
        return self._polls > 0 or (self._seen > 0 and time.monotonic() - self._seen < QUIET_S)

    async def handle(self, raw: bytes, signature: str, host: str = "") -> tuple[bytes, str]:
        """One signed question from the PC to one signed answer. Raises PermissionError or ValueError."""
        if not self.key or not hmac.compare_digest(sign(self.key, b"pc", raw).encode(), signature.encode()):
            raise PermissionError("bad signature")
        asked = raw[:NONCE]
        body = json.loads(scramble(self.key, b"pc", asked, raw[NONCE:]))
        if len(asked) < NONCE or not isinstance(body, dict):
            raise ValueError("not a question")
        fresh = body.get("token") in self._tokens
        if fresh:
            self._tokens.remove(body["token"])
        # without a fresh token it could be a recording: nothing in it counts, and it only gets a token to try again with
        out = {"took": fresh, "do": await self.poll(body, host) if fresh else []}
        out["next"] = secrets.token_hex(16)
        self._tokens.append(out["next"])
        nonce = secrets.token_bytes(NONCE)
        reply = nonce + scramble(self.key, b"deck", nonce, json.dumps(out).encode())
        return reply, sign(self.key, b"deck", asked, reply)

    async def poll(self, body: dict[str, Any], host: str = "") -> list[dict[str, Any]]:
        """Takes in results, and holds on until there's a job."""
        if not self.online:
            log.info("PC connected")
        self.name = clean(body.get("name"), 40)
        self.system = clean(body.get("system"), 20)
        self.commands = body.get("commands") is True
        self.paused = body.get("paused") is True
        self._seen = time.monotonic()
        self._note_mac(host)
        for r in body.get("results") or []:
            if not isinstance(r, dict):
                continue
            for q in self._jobs:
                if q.id == r.get("id") and not q.result.done():
                    q.result.set_result(r)
        self._latest += 1
        mine = self._latest
        self._wake.set()                # an older question still open is from before a drop: let it go
        self._wake = asyncio.Event()
        self._polls += 1
        jobs: list[_Queued] = []
        try:
            end = time.monotonic() + POLL_S
            while mine == self._latest:
                jobs = [q for q in self._jobs if not q.taken]
                left = end - time.monotonic()
                if jobs or left <= 0:
                    break
                wake = self._wake
                try:
                    await asyncio.wait_for(wake.wait(), left)
                except asyncio.TimeoutError:
                    pass
                if mine == self._latest and wake.is_set():
                    self._wake = asyncio.Event()
            if mine != self._latest:
                jobs = []
            for q in jobs:
                q.taken = True
        finally:
            self._polls -= 1
            self._seen = max(self._seen, time.monotonic())
        return [{"id": q.id, "action": q.job.action, "target": q.job.target} for q in jobs]

    # ---- VESPER's side ---------------------------------------------------------

    def why_not(self) -> str | None:
        if not self.key:
            return "Your PC isn't connected to me yet. Run bash pc.sh in my folder on the deck to set it up."
        if not self.online:
            return "I can't reach your PC. It's off, asleep, or VESPER PC isn't running on it."
        if self.paused:
            return "PC control is paused on your PC."
        return None

    def refusal(self) -> str | None:
        """Why a model may not use the PC right now, whatever it was told to do."""
        if self.tainted:
            return ("Not available after reading the web or Wikipedia, because other people wrote that. Tell the user to say exactly "
                    "what to do on their PC, or to start a new conversation.")
        if not self.mentioned:
            return "The user didn't ask for anything on their PC. If they did mean that, have them say \"on my PC\"."
        return None

    def prepare(self, action: str, target: str = "") -> Job:
        """A job worth asking about or doing, or PCError with the reason why not."""
        if action not in NOW | ASK_FIRST:
            raise PCError("I can't do that on your PC.")
        if why := self.why_not():
            raise PCError(why)
        target = str(target or "").strip()
        if action in {"open", "close", "run"} and not target:
            raise PCError(f"{action.capitalize()} what?")
        if action == "run":
            if not self.near:
                raise PCError("I only run PC commands when you ask on the deck itself or over Tailscale.")
            if not self.commands:
                raise PCError("Commands are switched off on your PC. Tick \"Allow commands\" in VESPER PC to turn them on.")
            if len(target) > MAX_COMMAND or not target.isprintable():
                raise PCError("That command is too long, or has characters I can't show you, so I won't run it.")
        elif len(target) > 200 or not target.isprintable():
            raise PCError("I didn't get that.")
        return Job(action, target)

    def question(self, job: Job) -> str:
        what = {
            "shutdown": "Shut down your PC? Anything unsaved could be lost.",
            "restart": "Restart your PC? Anything unsaved could be lost.",
            "close": f"Close {job.target} on your PC?",
            "open": f"Open {job.target} on your PC?",
            "run": f"Run this on your PC? {job.target}",
        }[job.action]
        return what + ("\n" if job.action == "run" else " ") + "Say yes within a minute."

    async def do(self, job: Job) -> tuple[bool, str]:
        """Sends a job to the PC. Returns (worked, sentence to say)."""
        try:
            self.prepare(job.action, job.target)     # things may have changed since the question
        except PCError as e:
            return False, str(e)
        self._next_id += 1
        q = _Queued(self._next_id, job)
        self._jobs.append(q)
        self._wake.set()
        try:
            r = await asyncio.wait_for(q.result, RUN_WAIT_S if job.action == "run" else WAIT_S)
        except asyncio.TimeoutError:
            if q.taken:
                return False, "Your PC took that but never said how it went, so I can't tell if it worked."
            return False, "Your PC didn't answer, so I didn't do it."
        finally:
            self._jobs.remove(q)
        said = clean(r.get("say"), 300) or ("Done." if r.get("ok") else "That didn't work.")
        out = clean(r.get("out"), MAX_OUTPUT, lines=True)
        return r.get("ok") is True, f"{said}\n{out}" if out else said

    # ---- turning it on ---------------------------------------------------------

    def _note_mac(self, host: str) -> None:
        """Wake-on-LAN needs the PC's hardware address; the deck already knows it from talking to it."""
        try:
            rows = [line.split() for line in self._arp.read_text().splitlines()[1:]]
        except OSError:
            return
        mac = next((r[3].lower() for r in rows if len(r) > 3 and r[0] == host), "")
        if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac) or mac in {self._mac, "00:00:00:00:00:00"}:
            return
        self._mac = mac
        try:
            store.save(self._file, {"mac": mac})
        except OSError as e:
            log.warning("couldn't save the PC's address: %s", e)

    def wake(self) -> str:
        if not self.key:
            return self.why_not() or ""
        if self.online:
            return "Your PC is already on."
        if not self._mac:
            return "I don't know your PC's address yet. It has to connect to me over your home network once first."
        packet = b"\xff" * 6 + bytes.fromhex(self._mac.replace(":", "")) * 16
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                s.sendto(packet, ("255.255.255.255", 9))
        except OSError:
            return "I couldn't send the wake-up signal. Is the deck on your home network?"
        return "I sent your PC the wake-up signal. It only works if Wake-on-LAN is turned on in its settings."

    def status(self) -> dict[str, Any] | None:
        if not self.key:
            return None
        return {"online": self.online, "name": self.name, "system": self.system, "commands": self.commands,
                "paused": self.paused}


# ---- plain words -----------------------------------------------------------------

_ON = r"(?:\s+on\s+(?:my|the)\s+(?:pc|computer|desktop|laptop))"
_PC = r"(?:my|the)\s+(?:pc|computer|desktop|laptop)"
SAYS_PC = re.compile(rf"\b{_PC}\b", re.I)
ABOUT_PC = re.compile(r"\b(?:pc|computer|laptop|desktop|windows|apps?|volume|music|songs?)\b", re.I)
_PATTERNS: list[tuple[str, str, str | None]] = [
    (rf"lock\s+{_PC}", "lock", None),
    (rf"(?:put\s+{_PC}\s+to\s+sleep|sleep\s+{_PC}|suspend\s+{_PC})", "sleep", None),
    (rf"(?:shut\s*down|turn\s+off|power\s+off)\s+{_PC}|(?:shut|turn|power)\s+{_PC}\s+(?:down|off)", "shutdown", None),
    (rf"(?:restart|reboot)\s+{_PC}", "restart", None),
    (r"(?:cancel|stop|abort)\s+(?:the|that)\s+(?:shut\s*down|restart|reboot)", "abort", None),
    (rf"(?:wake(?:\s+up)?|turn\s+on|power\s+on|boot(?:\s+up)?)\s+{_PC}|(?:wake|turn|power|boot)\s+{_PC}\s+(?:up|on)", "wake", None),
    (rf"(?:how(?:'s|\s+is)\s+{_PC}(?:\s+doing)?|is\s+{_PC}\s+(?:on|online|awake))", "status", None),
    (rf"(?:turn\s+(?:it|the\s+volume)\s+up|(?:turn\s+)?(?:the\s+)?volume\s+up|louder){_ON}?", "volume", "up"),
    (rf"(?:turn\s+(?:it|the\s+volume)\s+down|(?:turn\s+)?(?:the\s+)?volume\s+down|quieter){_ON}?", "volume", "down"),
    (rf"(?:un)?mute\s+(?:{_PC}|(?:the\s+)?(?:sound|volume|music){_ON}?)", "volume", "mute"),
    (rf"(?:set|turn)\s+(?:the\s+)?volume\s+(?:up\s+|down\s+)?to\s+(?P<n>\d{{1,3}})\s*(?:%|percent)?{_ON}?", "volume", None),
    (rf"(?:play|pause|resume|stop)\s+(?:the\s+|my\s+)?(?:music|song|video){_ON}?", "media", "play"),
    (rf"(?:(?:play\s+)?(?:the\s+)?next|skip(?:\s+(?:this|the))?)\s+(?:song|track|video){_ON}?", "media", "next"),
    (rf"(?:play\s+)?(?:the\s+)?(?:previous|last)\s+(?:song|track){_ON}?", "media", "previous"),
    (rf"run\s+(?:the\s+|this\s+)?command\s+(?P<what>.+?)(?:{_ON})?", "run", None),
    (rf"run\s+(?P<what>.+?){_ON}", "open or run", None),
    (rf"(?:open|launch|start)(?:\s+up)?\s+(?P<what>.+?){_ON}", "open", None),
    (r"(?:open|launch)(?:\s+up)?\s+(?P<what>\S+(?:\s+\S+){0,3})", "maybe open", None),
    (rf"(?:close|quit|exit|kill)\s+(?P<what>.+?){_ON}", "close", None),
    (r"(?:close|quit)\s+(?P<what>\S+(?:\s+\S+){0,2})", "close", None),
]
PATTERNS = [(re.compile(rf"^(?:(?:can|could|will)\s+you\s+)?(?:please\s+)?{p}$", re.I), a, t) for p, a, t in _PATTERNS]


def parse(text: str) -> Job | None:
    """"Lock my PC", "open discord", "run ipconfig on my pc". "open or run" and "maybe open" are for the router."""
    text = re.sub(r"[\s,]+(?:please|thanks|thank\s+you)[\s.!]*$", "", text.strip(), flags=re.I)
    text = re.sub(r"(?<=[^\s.])[.!?]+$", "", text)      # speech ends in a full stop; "git add ." keeps its own
    for pattern, action, target in PATTERNS:
        m = pattern.match(text)
        if m:
            groups = m.groupdict()
            what = target or groups.get("what") or groups.get("n") or ""
            if action == "volume" and what.isdigit():
                what = str(min(100, int(what)))
            if "open" in action or action == "close":
                what = re.sub(r"^(?:the|my|up)\s+|\s+app$", "", what.strip(" \"'"), flags=re.I)
            return Job(action, what.strip())
    return None
