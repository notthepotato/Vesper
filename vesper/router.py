"""Decides who answers, cheapest first:

  instant  plain code: the time and date, listing / saving / deleting notes. No model at all.
  local    the on-device model (Ollama): chat, weather, printers, everyday questions. Free.
  claude   Claude on your Pro plan: anything that needs the web, research or real smarts, when you say
           "ask Claude ...", or when the local model hands over or isn't available.

VESPER_BRAIN picks the policy: auto (the above), local (never Claude) or claude (always Claude).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import Counter
from datetime import datetime
from typing import Callable
from zoneinfo import ZoneInfo

import httpx

from .brain import Brain, Reply
from .config import Settings
from .local import LocalBrain, LocalError
from .tools import build_tools

log = logging.getLogger("vesper.router")

FORCE_CLAUDE = re.compile(r"^\s*(?:hey\s+|ok\s+)?(?:ask\s+claude|claude)\b[\s,:;.-]*(.*)$", re.I | re.S)
NEEDS_WEB = re.compile(
    r"\b(search|look\s+up|google|latest|news|headlines?|this\s+week|right\s+now\s+in\s+the\s+world|"
    r"price\s+of|stock|score|who\s+won|release\s+date|just\s+(?:came\s+out|released)|"
    r"current(?:ly)?\s+(?:ceo|president|price|version|champion))\b",
    re.I,
)
ASK_TIME = re.compile(r"^\s*(?:what(?:'s|\s+is)\s+the\s+time|what\s+time\s+is\s+it)\b[\s?.!]*$", re.I)
ASK_DATE = re.compile(
    r"^\s*(?:what(?:'s|\s+is)\s+(?:the\s+date|today'?s\s+date)|what\s+day\s+is\s+(?:it|today))\b[\s?.!]*(?:today)?[\s?.!]*$",
    re.I,
)
LIST_NOTES = re.compile(
    r"^\s*(?:what\s+do\s+you\s+remember|what\s+have\s+you\s+saved|(?:list|show)\s+(?:my\s+|the\s+)?notes)\b[\s?.!]*$",
    re.I,
)
REMEMBER = re.compile(r"^\s*(?:please\s+)?remember\s+(?:that\s+)?(.+?)\s*$", re.I | re.S)
FORGET = re.compile(r"^\s*(?:please\s+)?(?:forget|delete)\s+note\s+(?:number\s+)?(\d+)[\s.!]*$", re.I)


class Router:
    def __init__(self, settings: Settings, http_factory: Callable[[], httpx.AsyncClient] | None = None):
        self.s = settings
        self.claude = Brain(settings, warn_login=settings.brain != "local")
        self.memory = self.claude.memory
        self.local: LocalBrain | None = None
        if settings.brain != "claude":
            tools = build_tools(settings, self.memory, client_factory=http_factory)
            self.local = LocalBrain(settings, self.memory, tools, client_factory=http_factory)
        self._lock = asyncio.Lock()
        self._last_activity = 0.0
        self._claude_fresh = False      # next Claude call starts a new session
        self._since_claude: list[tuple[str, str]] = []   # exchanges Claude hasn't seen yet
        self.answered: Counter[str] = Counter()
        self.last_brain: str | None = None
        self.last_cost_usd: float | None = None
        self.last_seconds: float | None = None
        self.last_error: str | None = None

    # ---- helpers ---------------------------------------------------------------
    def _now(self) -> datetime:
        return datetime.now(ZoneInfo(self.s.timezone))

    def _stamp(self) -> str:
        return self._now().strftime("%A %B %-d %Y, %-I:%M %p %Z")

    def _instant(self, text: str) -> str | None:
        """Answers that need no model at all."""
        if ASK_TIME.match(text):
            return "It's " + self._now().strftime("%-I:%M %p") + "."
        if ASK_DATE.match(text):
            return "It's " + self._now().strftime("%A, %B %-d") + "."
        if LIST_NOTES.match(text):
            notes = self.memory.notes
            if not notes:
                return "Nothing saved yet."
            return "Saved notes: " + " ".join(f"Note {n.id}: {n.text}." for n in notes)
        m = FORGET.match(text)
        if m:
            removed = self.memory.remove(int(m.group(1)))
            return f"Done, note {removed.id} is gone." if removed else f"There's no note {m.group(1)}."
        m = REMEMBER.match(text)
        if m and not text.rstrip().endswith("?") and len(m.group(1)) > 3:
            note = self.memory.add(m.group(1).rstrip("."))
            return f"Got it. Saved as note {note.id}."
        return None

    def _context_for_claude(self) -> str:
        if not self._since_claude:
            return ""
        lines = []
        for user, reply in self._since_claude[-4:]:
            lines.append(f"User: {user}")
            lines.append(f"{self.s.name}: {reply}")
        return "(Earlier in this conversation, answered on-device:\n" + "\n".join(lines) + ")\n"

    def _finish(self, reply: Reply, user_text: str) -> Reply:
        self.answered[reply.brain] += 1
        self.last_brain = reply.brain
        self.last_cost_usd = reply.cost_usd
        self.last_seconds = reply.seconds
        self.last_error = reply.error
        self._last_activity = time.monotonic()
        if reply.brain == "claude":
            self._since_claude = []
        else:
            self._since_claude.append((user_text, reply.reply))
        if self.local and not reply.error:
            self.local.add_exchange(f"[{self._stamp()}] {user_text}", reply.reply)
        return reply

    def _plain(self, text: str, brain: str, start: float, new: bool, error: str | None = None) -> Reply:
        return Reply(
            reply=text,
            session_id=None,
            new_conversation=new,
            cost_usd=None,
            seconds=round(time.monotonic() - start, 2),
            error=error,
            brain=brain,
        )

    async def _claude(self, text: str, start: float, new: bool, note: str | None = None) -> Reply:
        fresh = new or self._claude_fresh
        self._claude_fresh = False
        r = await self.claude.ask(text, new_conversation=fresh, context=self._context_for_claude())
        r.brain = "claude"
        r.seconds = round(time.monotonic() - start, 2)
        r.new_conversation = new  # the conversation, not just Claude's side of it
        r.routed = note
        if r.error and self.local and self.local.up is not False and not (note or "").startswith("local model down"):
            # Claude failed (offline, logged out, limit hit): let the local model answer as best it can
            try:
                res = await self.local.chat(f"[{self._stamp()}] {text}", allow_escalate=False)
            except LocalError:
                return r
            if res.reply:
                fallback = self._plain(res.reply, "local", start, new)
                fallback.routed = f"Claude unavailable ({r.error})"
                return fallback
        return r

    # ---- public ------------------------------------------------------------------
    async def reset(self) -> None:
        async with self._lock:
            self._new_conversation()

    def _new_conversation(self) -> None:
        self._since_claude = []
        self._claude_fresh = True
        if self.local:
            self.local.reset()

    async def ask(self, user_text: str, new_conversation: bool = False) -> Reply:
        async with self._lock:
            start = time.monotonic()
            text = user_text.strip()
            expired = start - self._last_activity > self.s.session_timeout_min * 60
            new = new_conversation or expired
            if new:
                self._new_conversation()
            mode = self.s.brain

            forced = FORCE_CLAUDE.match(text)
            if mode == "claude":
                return self._finish(await self._claude(text, start, new), text)
            if forced:
                question = forced.group(1).strip() or text
                if mode == "local":
                    return self._finish(
                        self._plain("Claude is switched off right now, so it's just me. Ask away.",
                                    "instant", start, new), text)
                return self._finish(await self._claude(question, start, new, note="you asked for Claude"), text)

            instant = self._instant(text)
            if instant is not None:
                return self._finish(self._plain(instant, "instant", start, new), text)

            if mode == "auto" and NEEDS_WEB.search(text):
                return self._finish(await self._claude(text, start, new, note="needs the web"), text)

            assert self.local is not None
            try:
                res = await self.local.chat(f"[{self._stamp()}] {text}")
            except LocalError as e:
                if mode == "auto":
                    log.warning("local model unavailable (%s), asking Claude", e)
                    return self._finish(await self._claude(text, start, new, note=f"local model down: {e}"), text)
                return self._finish(self._plain(
                    "My on-device brain isn't answering right now. Check that Ollama is running.",
                    "local", start, new, error=str(e)), text)
            if res.escalate:
                if mode == "auto":
                    return self._finish(await self._claude(text, start, new, note=f"local model passed: {res.reason}"), text)
                return self._finish(self._plain(
                    "That one needs Claude or the web, and Claude is switched off right now.",
                    "local", start, new), text)
            return self._finish(self._plain(res.reply, "local", start, new), text)

    async def warm(self) -> None:
        if self.local:
            await self.local.warm()

    async def status(self) -> dict:
        st = self.claude.status()
        local_ok = await self.local.ping() if self.local else None
        st.update(
            {
                "busy": self._lock.locked() or st["busy"],
                "brain_mode": self.s.brain,
                "local_model": self.s.local_model or None,
                "local_up": local_ok,
                "local_error": (self.local.error or None) if self.local else None,
                "local_tools": self.local.native_tools if self.local else None,
                "answered": dict(self.answered),
                "asks": sum(self.answered.values()),
                "claude_asks": self.claude.asks,
                "last_brain": self.last_brain,
                "last_cost_usd": self.last_cost_usd,
                "last_seconds": self.last_seconds,
                "last_error": self.last_error,
            }
        )
        idle = time.monotonic() - self._last_activity if self._last_activity else None
        st["session_active"] = idle is not None and idle <= self.s.session_timeout_min * 60 and (
            bool(self._since_claude) or st["session_active"] or bool(self.local and self.local.history)
        )
        st["idle_seconds"] = round(idle, 1) if idle is not None else None
        return st
