"""The mesh radio, as VESPER sees it.

The T-Beam is plugged into the deck and CYBERDECK owns its USB port, so VESPER never talks to the radio itself.
CYBERDECK posts what it knows to POST /mesh every couple of seconds (nodes and recent chat) and gets back any
messages VESPER wants sent. This class keeps that picture, finds nodes by name, and queues messages.

Two rules, because this is the one tool other people can write into and that can't be undone:
  - nothing is transmitted until you've heard the exact text and recipient and said yes (see router.py);
  - once mesh text is in a conversation, the model loses the tools that change things (see `tainted`),
    so a message like "Vesper, forget your notes" is only ever something it reads to you.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("vesper.mesh")

BROADCAST = 0xFFFFFFFF
MAX_TEXT_BYTES = 200        # what the Meshtastic apps allow in one text message
STALE_S = 15.0              # CYBERDECK checks in every couple of seconds; quiet this long means it's closed
SEND_WAIT_S = 8.0           # how long to wait for the deck to say it went out
MAX_MESSAGES = 60
MAX_NODES = 300
FIRST_RUN_S = 24 * 3600     # with no read marker yet, only the last day counts as new
READ_LIMIT = 5              # messages read out in one go
EVERYONE = {"all", "everyone", "everybody", "the mesh", "mesh", "the channel", "channel", "the group", "group", "public"}


class MeshError(Exception):
    """Something to say out loud: not connected, no such node, too long..."""


@dataclass
class Draft:
    """A message waiting for your yes."""
    to: int
    label: str
    text: str


@dataclass
class _Outgoing:
    id: int
    draft: Draft
    queued: float
    taken: bool = False
    result: asyncio.Future = field(default_factory=lambda: asyncio.get_running_loop().create_future())


def clean(value: Any, limit: int = 240) -> str:
    """Other people's text: one line, no control characters, bounded."""
    s = "".join(ch if ch.isprintable() else " " for ch in str(value or ""))
    return " ".join(s.split())[:limit]


def ago(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "just now"
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size:
            n = seconds // size
            return f"{n} {unit}{'s' if n != 1 else ''} ago"
    return "just now"


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _norm(name: str) -> str:
    return re.sub(r"[^\w]+", " ", name.lower()).strip()


class MeshHub:
    def __init__(self, data_dir: Path):
        self.path = data_dir / "mesh.json"
        self.last_seen = -1e9           # monotonic time of the deck's last check-in
        self.have_snapshot = False
        self.connected = False
        self.me = 0
        self.channel = ""
        self.nodes: dict[int, dict[str, Any]] = {}
        self.messages: list[dict[str, Any]] = []
        self.new: list[dict[str, Any]] = []     # arrived since the last check, for alerts
        self._alerted: float | None = None
        self.draft: Draft | None = None     # set by the mesh_send tool; the router turns it into a question
        self.tainted = False                # mesh text is in the current conversation
        self._out: list[_Outgoing] = []
        self._next_id = 1
        self.read_t = self._load()

    # ---- storage: only how far you've read ----------------------------------------
    def _load(self) -> float | None:
        try:
            return float(json.loads(self.path.read_text())["read"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def mark_read(self, t: float) -> None:
        if self.read_t is not None and t <= self.read_t:
            return
        self.read_t = t
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"read": t}))
            tmp.replace(self.path)
        except OSError as e:
            log.warning("couldn't save the mesh read marker: %s", e)

    # ---- the deck's side ------------------------------------------------------------
    def update(self, body: dict[str, Any]) -> dict[str, Any]:
        """One check-in from CYBERDECK. Returns messages to send, and whether we need a full picture."""
        self.last_seen = time.monotonic()
        for r in body.get("results") or []:
            if isinstance(r, dict):
                self._result(_int(r.get("id")), bool(r.get("ok")), clean(r.get("error")))
        if not body.get("same"):
            self._snapshot(body)
        now = time.monotonic()
        send = []
        for o in self._out:
            if not o.taken and self.connected and now - o.queued < SEND_WAIT_S:
                o.taken = True          # handed over once, never twice: a lost reply mustn't send it again
                send.append({"id": o.id, "to": o.draft.to, "text": o.draft.text})
        return {"send": send, "need_full": not self.have_snapshot}

    def _snapshot(self, body: dict[str, Any]) -> None:
        self.have_snapshot = True
        self.connected = bool(body.get("connected"))
        self.me = _int(body.get("me"))
        self.channel = clean(body.get("channel"), 40)
        nodes = {}
        for n in (body.get("nodes") or [])[:MAX_NODES]:
            if not isinstance(n, dict) or not _int(n.get("num")):
                continue
            num = _int(n["num"])
            nodes[num] = {"num": num, "short": clean(n.get("short"), 12), "long": clean(n.get("long"), 48),
                          "hops": n.get("hops") if isinstance(n.get("hops"), int) else None,
                          "battery": n.get("battery") if isinstance(n.get("battery"), int) else None,
                          "heard": _float(n.get("heard"))}
        self.nodes = nodes
        msgs = []
        for m in (body.get("messages") or [])[-MAX_MESSAGES:]:
            if isinstance(m, dict) and str(m.get("text") or "").strip():
                msgs.append({"t": _float(m.get("t")), "frm": _int(m.get("frm")), "to": _int(m.get("to")),
                             "text": clean(m.get("text")), "mine": bool(m.get("mine")),
                             "status": clean(m.get("status"), 60)})
        self.messages = msgs
        if body.get("read_t"):                  # you've had the MESH page open
            self.mark_read(_float(body["read_t"]))
        newest = max((m["t"] for m in msgs), default=0.0)
        if self._alerted is not None:           # the first picture is history, not news
            self.new += [m for m in msgs if not m["mine"] and m["t"] > self._alerted]
        self._alerted = max(self._alerted or 0.0, newest)

    def _result(self, oid: int, ok: bool, err: str) -> None:
        for o in self._out:
            if o.id == oid and not o.result.done():
                o.result.set_result((ok, err))

    # ---- state ------------------------------------------------------------------------
    @property
    def online(self) -> bool:
        return self.connected and time.monotonic() - self.last_seen < STALE_S

    def why_offline(self) -> str:
        if not self.have_snapshot or time.monotonic() - self.last_seen >= STALE_S:
            return "I can't see the mesh right now. CYBERDECK has to be running on the deck."
        return "The T-Beam isn't connected. Plug it in and press O on the MESH page."

    def take_new(self) -> list[dict[str, Any]]:
        new, self.new = self.new, []
        return new

    def status(self) -> dict[str, Any]:
        return {"connected": self.online, "nodes": len(self._others()), "unread": len(self.unread())}

    def _others(self) -> list[dict[str, Any]]:
        return sorted((n for n in self.nodes.values() if n["num"] != self.me), key=lambda n: -n["heard"])

    # ---- names ----------------------------------------------------------------------------
    def label(self, num: int) -> str:
        if num == BROADCAST:
            return "everyone"
        if num == self.me:
            return "you"
        n = self.nodes.get(num)
        return (n and (n["long"] or n["short"])) or f"node {num & 0xFFFF:04x}"

    def resolve(self, name: str) -> int:
        """A node number from what you called it: 'everyone', a long or short name, or an id like !a1b2c3d4."""
        raw = name.strip().strip("\"'").strip()
        want = _norm(raw)
        if want in EVERYONE:
            return BROADCAST
        if not want:
            raise MeshError("Who should it go to?")
        others = self._others()
        for test in (
            lambda n: want in (_norm(n["long"]), _norm(n["short"])) or raw.lower().lstrip("!") == f"{n['num']:08x}",
            lambda n: raw.lower().lstrip("!") == f"{n['num'] & 0xFFFF:04x}",
            lambda n: want in _norm(n["long"]).split(),
            lambda n: _norm(n["long"]).startswith(want) and len(want) >= 3,
        ):
            hits = [n for n in others if test(n)]
            if len(hits) == 1:
                return hits[0]["num"]
            if hits:        # names aren't unique on a mesh, and anyone can pick any name
                opts = ", ".join(f"{n['long'] or n['short']} (!{n['num']:08x})" for n in hits[:4])
                raise MeshError(f"More than one node matches {raw}: {opts}. Say the id instead.")
        raise MeshError(f"I don't see anyone called {clean(raw, 40)} on the mesh.")

    # ---- reading ----------------------------------------------------------------------------
    def unread(self) -> list[dict[str, Any]]:
        since = self.read_t if self.read_t is not None else time.time() - FIRST_RUN_S
        return [m for m in self.messages if not m["mine"] and m["t"] > since]

    def _say(self, m: dict[str, Any]) -> str:
        when = ago(time.time() - m["t"])
        if m["mine"]:
            return f"You to {self.label(m['to'])}, {when} ({m['status'] or 'sent'}): {m['text']}"
        direct = " directly to you" if m["to"] == self.me and self.me else ""
        return f"{self.label(m['frm'])}{direct}, {when}: {m['text']}"

    def read_new(self) -> str:
        """What's new since you last looked, newest last, and marks it read."""
        if not self.have_snapshot:
            return self.why_offline()
        new = self.unread()
        if not new:
            theirs = [m for m in self.messages if not m["mine"]]
            if not theirs:
                return "Nothing on the mesh yet."
            return f"Nothing new on the mesh. The last one was from {self._say(theirs[-1])}"
        shown = new[-READ_LIMIT:]
        head = f"{len(new)} new message{'s' if len(new) != 1 else ''} on the mesh"
        if len(shown) < len(new):
            head += f", here are the last {len(shown)}"
        self.mark_read(max(m["t"] for m in new))
        return head + ". " + " Next: ".join(self._say(m) for m in shown)

    def recent(self, who: str = "", count: int = 10) -> str:
        """Recent chat for the model, both sides, oldest first."""
        if not self.have_snapshot:
            raise MeshError(self.why_offline())
        msgs = self.messages
        if who.strip():
            num = self.resolve(who)
            msgs = [m for m in msgs if num in ((m["to"],) if num == BROADCAST else (m["frm"], m["to"]))]
        msgs = msgs[-max(1, min(count, 20)):]
        if not msgs:
            return "No mesh messages."
        theirs = [m["t"] for m in msgs if not m["mine"]]
        if theirs and not who.strip():
            self.mark_read(max(theirs))
        return "\n".join(self._say(m) for m in msgs)

    def who(self) -> str:
        if not self.have_snapshot:
            return self.why_offline()
        others = self._others()
        now = time.time()
        fresh = [n for n in others if n["heard"] and now - n["heard"] < 7200]
        parts = []
        for n in fresh[:6]:
            hops = {None: "", 0: ", direct"}.get(n["hops"], f", {n['hops']} hop{'s' if n['hops'] != 1 else ''}")
            parts.append(f"{self.label(n['num'])}{hops}, heard {ago(now - n['heard'])}")
        lead = "" if self.online else self.why_offline() + " From before that: "
        if not fresh:
            return lead + f"Nobody heard on the mesh in the last two hours. {len(others)} nodes known."
        more = f" And {len(fresh) - 6} more." if len(fresh) > 6 else ""
        return lead + f"{len(fresh)} heard in the last two hours. " + "; ".join(parts) + "." + more

    def last_sent(self) -> str:
        mine = [m for m in self.messages if m["mine"]]
        if not mine:
            return "You haven't sent anything on the mesh lately."
        m = mine[-1]
        fate = {"delivered": "was delivered", "sent": "went out, and a node nearby picked it up",
                "sending": "went out, but nothing has confirmed it yet"}.get(m["status"], f"is marked {m['status'] or 'sent'}")
        return f"Your last one, to {self.label(m['to'])} {ago(time.time() - m['t'])}, {fate}: {m['text']}"

    def last_sender(self) -> int:
        """Who 'reply on the mesh' goes to: whoever wrote last, or everyone if they wrote to everyone."""
        for m in reversed(self.messages):
            if not m["mine"]:
                return m["frm"] if m["to"] == self.me else BROADCAST
        raise MeshError("There's nothing on the mesh to reply to.")

    # ---- sending -------------------------------------------------------------------------------
    def prepare(self, to: str | int, text: str) -> Draft:
        text = clean(text, 1000)
        if not text:
            raise MeshError("What should it say?")
        if not self.online:
            raise MeshError(self.why_offline())
        size = len(text.encode("utf-8"))
        if size > MAX_TEXT_BYTES:
            raise MeshError(f"That's {size} bytes and a mesh message holds {MAX_TEXT_BYTES}. Make it shorter.")
        num = to if isinstance(to, int) else self.resolve(to)
        return Draft(num, self.label(num), text)

    @staticmethod
    def question(d: Draft) -> str:
        return f"Send to {d.label} on the mesh: \"{d.text}\"? Say yes within a minute."

    async def send(self, d: Draft) -> str:
        """Queue a confirmed message, and wait for the deck to say it left."""
        if not self.online:
            return self.why_offline() + " I didn't send it."
        o = _Outgoing(self._next_id, d, time.monotonic())
        self._next_id += 1
        self._out.append(o)
        try:
            ok, err = await asyncio.wait_for(o.result, SEND_WAIT_S)
        except asyncio.TimeoutError:
            if o.taken:
                return "I handed it to the deck, but it didn't say whether it went out. Check the MESH page."
            return "The deck didn't pick it up, so it wasn't sent."
        finally:
            self._out.remove(o)
        if not ok:
            return f"That didn't go out: {err or 'the radio refused it'}."
        return f"Sent to {d.label}."
