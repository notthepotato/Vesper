"""Decides who answers, cheapest first:

  instant  plain code: the time and date, notes, reminders, and cancelling a print (after you confirm).
           No model at all.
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

from .alerts import Alerts, fetch_printer
from .brain import Brain, Reply
from .config import Settings
from .local import LocalBrain, LocalError
from .tools import build_tools, describe_due, parse_clock, send_printer_command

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

_DUR = r"\d+(?:\.\d+)?\s*(?:d|days?|h|hrs?|hours?|m|mins?|minutes?|s|secs?|seconds?)(?![a-z])(?:\s*(?:and\s+)?\d+(?:\.\d+)?\s*(?:h|hrs?|hours?|m|mins?|minutes?|s|secs?|seconds?)(?![a-z]))*"
_CLOCKTIME = r"\d{1,2}(?::\d{2})?\s*(?:am|pm|a\.m\.|p\.m\.)?"
REMIND_IN = re.compile(rf"^\s*(?:please\s+)?remind\s+me\s+in\s+(?P<dur>{_DUR})\s+(?:to|that|about)\s+(?P<what>.+?)\s*$", re.I | re.S)
REMIND_IN_AFTER = re.compile(rf"^\s*(?:please\s+)?remind\s+me\s+(?:to|that|about)\s+(?P<what>.+?)\s+in\s+(?P<dur>{_DUR})[\s.!]*$", re.I | re.S)
REMIND_AT = re.compile(rf"^\s*(?:please\s+)?remind\s+me\s+at\s+(?P<at>{_CLOCKTIME})\s+(?:to|that|about)\s+(?P<what>.+?)\s*$", re.I | re.S)
REMIND_AT_AFTER = re.compile(rf"^\s*(?:please\s+)?remind\s+me\s+(?:to|that|about)\s+(?P<what>.+?)\s+at\s+(?P<at>{_CLOCKTIME})[\s.!]*$", re.I | re.S)
LIST_REMINDERS = re.compile(
    r"^\s*(?:what\s+are\s+my\s+reminders|(?:list|show)\s+(?:my\s+|the\s+)?reminders|any\s+reminders)\b[\s?.!]*$", re.I)
CANCEL_REMINDER = re.compile(r"^\s*(?:cancel|delete|remove)\s+reminder\s+(?:number\s+)?(\d+)[\s.!]*$", re.I)
CANCEL_PRINT = re.compile(
    r"^\s*(?:please\s+)?(?:cancel|abort|kill)\s+(?:the\s+)?(?:(?P<a>[\w-]+?)(?:'s)?\s+)?print(?:ing|\s+job)?"
    r"(?:\s+on\s+(?:the\s+)?(?P<b>[\w-]+))?[\s.!]*$", re.I)
CONFIRM = re.compile(r"^\s*(?:yes|yeah|yep|yup|confirm|do\s+it)\b[\s,]*(?:cancel(?:\s+it)?|please|do\s+it)?[\s.!]*$", re.I)
CONFIRM_WINDOW_S = 60.0

_UNIT_S = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def parse_duration(text: str) -> float | None:
    """'20 minutes', '1h30m', '2 hours and 15 min' -> seconds."""
    total = 0.0
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)\s*([a-z]+)", text.lower()):
        key = "m" if unit.startswith("mi") or unit == "m" else unit[0]
        if key not in _UNIT_S:
            return None
        total += float(num) * _UNIT_S[key]
    return total or None


class Router:
    def __init__(self, settings: Settings, http_factory: Callable[[], httpx.AsyncClient] | None = None):
        self.s = settings
        self.alerts = Alerts(settings, http_factory)
        self.claude = Brain(settings, warn_login=settings.brain != "local", alerts=self.alerts)
        self.memory = self.claude.memory
        self.local: LocalBrain | None = None
        self._http_factory = http_factory
        self._pending_cancel: tuple[str, str, float] | None = None   # printer, url, expiry (monotonic)
        if settings.brain != "claude":
            tools = build_tools(settings, self.memory, client_factory=http_factory, alerts=self.alerts)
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
        reminder = self._reminder(text)
        if reminder is not None:
            return reminder
        m = REMEMBER.match(text)
        if m and not text.rstrip().endswith("?") and len(m.group(1)) > 3:
            note = self.memory.add(m.group(1).rstrip("."))
            return f"Got it. Saved as note {note.id}."
        return None

    def _reminder(self, text: str) -> str | None:
        if LIST_REMINDERS.match(text):
            rems = self.alerts.reminders
            if not rems:
                return "No reminders waiting."
            return " ".join(f"Reminder {r.id} {describe_due(r.due, self.s.timezone)}: {r.text}." for r in rems)
        m = CANCEL_REMINDER.match(text)
        if m:
            gone = self.alerts.cancel(int(m.group(1)))
            return f"Cancelled reminder {gone.id}." if gone else f"There's no reminder {m.group(1)}."
        due = what = None
        m = REMIND_IN.match(text) or REMIND_IN_AFTER.match(text)
        if m:
            secs = parse_duration(m.group("dur"))
            if secs and secs <= 60 * 86400:
                due, what = time.time() + secs, m.group("what")
        else:
            m = REMIND_AT.match(text) or REMIND_AT_AFTER.match(text)
            if m:
                at = parse_clock(m.group("at"), self._now())
                if at:
                    due, what = at.timestamp(), m.group("what")
        if due is None or not what:
            return None
        try:
            rem = self.alerts.add(due, what.rstrip(".!"))
        except ValueError as e:
            return str(e).capitalize() + "."
        push = " I'll ping your phone too." if self.s.ntfy_url else ""
        return f"Reminder set {describe_due(rem.due, self.s.timezone)}: {rem.text}.{push}"

    async def _print_cancel(self, text: str) -> str | None:
        """Cancelling a print is never left to a model: you ask, VESPER checks, you confirm within a minute."""
        pending, self._pending_cancel = self._pending_cancel, None
        if pending and CONFIRM.match(text):
            name, url, expiry = pending
            if time.monotonic() > expiry:
                return "That was more than a minute ago, so I didn't cancel anything. Ask again if you still want to."
            async with self._client() as client:
                _, msg = await send_printer_command(client, name, url, self.s.moonraker_api_key, "cancel")
            return msg
        m = CANCEL_PRINT.match(text)
        if not m or not self.s.printers:
            return None
        wanted = (m.group("b") or m.group("a") or "").lower()
        if wanted in {"the", "this", "my", "current", "3d"}:
            wanted = ""
        if wanted:
            hits = {n: u for n, u in self.s.printers.items() if wanted in n or n in wanted}
            if not hits:
                return f"I don't know a printer called {wanted}. I know: {', '.join(self.s.printers)}."
        else:
            hits = dict(self.s.printers)
        printing = {}
        async with self._client() as client:
            for name, url in hits.items():
                try:
                    st = await fetch_printer(client, url, self.s.moonraker_api_key)
                except (httpx.HTTPError, KeyError, ValueError):
                    continue
                ps = st.get("print_stats", {})
                if ps.get("state") in ("printing", "paused"):
                    printing[name] = (url, ps.get("filename") or "")
        if not printing:
            return ("Nothing is printing on " + (wanted or "any of your printers") + ", so there's nothing to cancel.")
        if len(printing) > 1:
            return f"More than one is printing ({', '.join(printing)}). Say which one to cancel."
        name, (url, fname) = next(iter(printing.items()))
        self._pending_cancel = (name, url, time.monotonic() + CONFIRM_WINDOW_S)
        what = f" {fname}" if fname else ""
        return f"Cancel {name}'s print{what}? That can't be undone. Say yes within a minute to confirm."

    def _client(self) -> httpx.AsyncClient:
        return self._http_factory() if self._http_factory else httpx.AsyncClient(timeout=8.0)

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

            instant = await self._print_cancel(text)
            if instant is None:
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
                "alerts": self.alerts.status(),
            }
        )
        idle = time.monotonic() - self._last_activity if self._last_activity else None
        st["session_active"] = idle is not None and idle <= self.s.session_timeout_min * 60 and (
            bool(self._since_claude) or st["session_active"] or bool(self.local and self.local.history)
        )
        st["idle_seconds"] = round(idle, 1) if idle is not None else None
        return st
