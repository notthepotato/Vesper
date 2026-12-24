"""Decides who answers, cheapest first:

  instant  plain code: the time and date, notes, reminders, the mesh radio, pausing a print, and the two
           things that need your "yes" first: cancelling a print and sending a mesh message. No model at all.
  local    the on-device model (Ollama): chat, weather, printers, everyday questions. Free.
  claude   Claude on your Pro plan: anything that needs the web, research or real smarts, when you say
           "ask Claude ...", or when the local model hands over or isn't available.

VESPER_BRAIN picks the policy: auto (the above), local (never Claude) or claude (Claude
instead of the local model; also what you get without one). Instant answers work in all three.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import re
import time
from collections import Counter
from datetime import datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

import httpx

from .agenda import Agenda, AgendaError
from .alerts import Alerts, fetch_printer
from .brain import Brain, Reply
from .config import Settings
from .lists import Lists
from .local import LocalBrain, LocalError
from .mesh import BROADCAST, Draft, MeshError, MeshHub
from . import everyday, timers
from .pc import ABOUT_PC, ASK_FIRST, Job, PCError, PCHub, SAYS_PC, parse as parse_pc
from .briefing import MORNING, briefing
from .room import Room
from .tools import build_tools, describe_due, parse_clock, send_printer_command
from .voice import Voice
from .when import parse_span, parse_when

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
_ONES = "one two three four five six seven eight nine ten".split()
SPOKEN_NUMBER = re.compile(rf"(?<=\breminder )({'|'.join(_ONES)})\b", re.I)       # "cancel reminder two"
CANCEL_PRINT = re.compile(
    r"^\s*(?:please\s+)?(?:cancel|abort|kill)\s+(?:the\s+)?(?:(?P<a>[\w-]+?)(?:'s)?\s+)?print(?:ing|\s+job)?"
    r"(?:\s+on\s+(?:the\s+)?(?P<b>[\w-]+))?[\s.!]*$", re.I)
CONFIRM = re.compile(r"^\s*(?:yes|yeah|yep|yup|confirm|do\s+it)\b[\s,]*(?:cancel(?:\s+it)?|please|do\s+it)?[\s.!]*$", re.I)
CONFIRM_SEND = re.compile(r"^\s*(?:yes|yeah|yep|yup|confirm|do\s+it|send(?:\s+it)?)\b[\s,]*(?:send(?:\s+it)?|please|do\s+it)?[\s.!]*$", re.I)
REFUSE = re.compile(r"^\s*(?:no|nope|nah|don'?t|do\s+not|never\s*mind|cancel(?:\s+(?:it|that))?|stop|wait|forget\s+it)\b[\s,]*"
                    r"(?:thanks|thank\s+you|don'?t|send(?:\s+it)?|(?:never\s*mind|cancel)(?:\s+(?:it|that))?|it|that|do\s+it)?[\s.!]*$", re.I)
CONFIRM_RUN = re.compile(r"^\s*(?:yes|yeah|yep|yup|confirm|do\s+it|run\s+it)\b[\s,]*(?:run(?:\s+it)?|please|do\s+it)?[\s.!]*$", re.I)
CONFIRM_WINDOW_S = 60.0
CLEAR_REMINDERS = re.compile(r"^\s*(?:please\s+)?(?:cancel|delete|remove|clear)\s+(?:all\s+(?:of\s+)?)?(?:my\s+|the\s+)?reminders[\s.!]*$", re.I)
CANCEL_ALARM = re.compile(r"^\s*(?:please\s+)?(?:cancel|delete|remove|stop|turn\s+off)\s+(?:the\s+|my\s+)?alarm[\s.!]*$", re.I)
PAUSE_PRINT = re.compile(
    r"^\s*(?:please\s+)?(?P<do>pause|resume|continue|unpause)\s+(?:the\s+|my\s+)?(?:(?P<a>[\w-]+?)(?:'s)?\s+)?print(?:ing|\s+job)?"
    r"(?:\s+on\s+(?:the\s+)?(?P<b>[\w-]+))?[\s.!]*$", re.I)

REMIND_ANY = re.compile(r"^\s*(?:please\s+)?remind\s+me\s+(?P<rest>.+?)\s*$", re.I | re.S)

# ---- the calendar. If the day isn't one plain code understands, the question goes on to a model.
_CAL = r"(?:my|the)\s+(?:calendar|schedule|agenda)"
CAL_READ = [re.compile(p + r"\s*(?P<when>.*?)[\s?.!]*$", re.I) for p in (
    rf"^\s*(?:what(?:'s|\s+is)|show(?:\s+me)?|read(?:\s+me)?|check|any(?:thing)?|is\s+there\s+anything)\s+(?:on\s+)?{_CAL}\b",
    r"^\s*what\s+does\s+my\s+(?:calendar|schedule|agenda|day|week)\s+look\s+like\b",
    r"^\s*(?:what\s+do\s+i\s+have|do\s+i\s+have\s+any(?:thing|\s+plans|\s+events|\s+appointments|\s+meetings))"
    r"(?:\s+(?:going\s+on|planned|scheduled|coming\s+up))?(?:\s+on(?=\s+(?:today|tomorrow|this|next)))?\b",
    r"^\s*am\s+i\s+(?:free|busy)\b",
)]
CAL_NEXT = re.compile(
    rf"^\s*(?:what(?:'s|\s+is)|when(?:'s|\s+is))\s+(?:my\s+next\s+(?:event|appointment|meeting|thing)|(?:next|coming\s+up)\s+on\s+{_CAL})[\s?.!]*$", re.I)
CAL_ADD = re.compile(r"^\s*(?:please\s+)?(?P<verb>add|put|schedule|create|book)\s+(?P<rest>.+?)\s*$", re.I | re.S)
ON_CAL = re.compile(r"\s*\b(?:to|on|onto|in|into)\s+(?:my|the)\s+calendar\b:?", re.I)
CAL_FILLER = re.compile(r"^\s*(?:(?:an?|the|new)\s+)*(?:calendar\s+)?(?:event|entry)\b\s*(?:(?:called|named|for)\s+)?:?\s*", re.I)
CAL_REMOVE = re.compile(
    r"^\s*(?:please\s+)?(?:delete|remove|cancel|take)\s+(?:event\s+(?:number\s+)?(?P<id>\d+)|"
    r"(?:the\s+|my\s+)?(?P<name>.+?)(?:\s+(?:event|appointment))?\s+(?:from|off(?:\s+of)?)\s+(?:my|the)\s+calendar)[\s.!]*$", re.I)
# These three only count when an event has that name; otherwise the question goes on.
CAL_WHEN = re.compile(r"^\s*(?:when(?:'s|\s+is)|what\s+time(?:'s|\s+is))\s+(?:my|the)\s+(?P<name>.+?)[\s?.!]*$", re.I)
CAL_CANCEL = re.compile(r"^\s*(?:please\s+)?(?:cancel|delete|remove)\s+(?:(?:my|the)\s+)?(?P<name>.+?)[\s.!]*$", re.I)
CAL_MOVE = re.compile(r"^\s*(?:please\s+)?(?:move|reschedule|change|push)\s+(?:(?:my|the)\s+)?(?P<name>.+?)\s+to\s+(?P<when>.+?)[\s.!]*$", re.I)
_KIND_OF_EVENT = re.compile(r"\s+(?:event|appointment|meeting)$", re.I)

# ---- the mesh radio. Every pattern needs the word "mesh", so nothing here can catch an ordinary question.
_MESH = r"mesh(?:tastic)?(?:\s+(?:radio|network|chat))?"
_ON_MESH = rf"(?:on|over|via|through|to)\s+(?:the\s+)?{_MESH}"
MESH_SEND = [re.compile(p + r"\s*$", re.I | re.S) for p in (
    # "mesh Dave: on my way"
    r"^\s*mesh\s+(?P<to>[^:]{1,48}?)\s*:\s*(?P<what>.+?)",
    # "send a mesh message to Dave saying on my way", "send a message to Dave on the mesh: on my way"
    r"^\s*(?:please\s+)?send\s+(?:a\s+)?(?:mesh\s+)?(?:message|msg|dm|text)\s+to\s+(?P<to>[^:]{1,48}?)"
    rf"(?:\s+{_ON_MESH})?\s*(?:\s(?:saying|that\s+says)\b|:)[\s:,]*(?P<what>.+?)",
    # "tell Dave on the mesh I'm on my way", "message Dave over the mesh that ..."
    rf"^\s*(?:please\s+)?(?:tell|message|text|dm|ping|send)\s+(?P<to>[^:]{{1,48}}?)\s+{_ON_MESH}\b[\s,:]*"
    r"(?:(?:that|saying|to\s+say)\s+)?(?P<what>.+?)",
    # "tell the mesh I'm on my way", "send to the mesh: ..."
    rf"^\s*(?:please\s+)?(?:tell|message|send\s+to)\s+(?P<to>the\s+mesh)\b[\s,:]*(?:(?:that|saying)\s+)?(?P<what>.+?)",
    # "send on my way to Dave on the mesh"
    rf"^\s*(?:please\s+)?(?:send|say)\s+(?P<what>.+?)\s+to\s+(?P<to>[^:]{{1,48}}?)\s+{_ON_MESH}[\s.!]*",
    # "send on my way on the mesh", "send on my way to the mesh"
    rf"^\s*(?:please\s+)?(?:send|say)\s+(?P<what>.+?)\s+{_ON_MESH}[\s.!]*",
)]
MESH_REPLY = re.compile(
    rf"^\s*(?:please\s+)?reply\s+{_ON_MESH}\b[\s,:]*(?:(?:with|saying|that)\s+)?(?P<what>.+?)\s*$", re.I | re.S)
MESH_READ = re.compile(
    rf"^\s*(?:(?:do\s+i\s+have|are\s+there|is\s+there|got)\s+)?(?:(?:any(?:thing)?|read|check|show|get|what(?:'s|\s+is|\s+are)?)\s+)?"
    rf"(?:me\s+)?(?:(?:my|the|any|new|latest|recent|unread)\s+)*(?:{_MESH}(?:\s+(?:messages?|msgs?|texts?|chat))?"
    rf"|(?:messages?|msgs?|texts?|chat|new|happening|going\s+on)\s+(?:on|over|from|in)\s+(?:the\s+)?{_MESH})[\s?.!]*$", re.I)
MESH_WHO = re.compile(
    rf"^\s*(?:(?:who(?:'s|\s+is|\s+all\s+is)|is\s+any(?:one|body))\s+(?:on|around\s+on|out\s+there\s+on)\s+(?:the\s+)?{_MESH}"
    rf"(?:\s+(?:right\s+now|now|today))?|(?:list|show)\s+(?:me\s+)?(?:the\s+)?mesh\s+nodes|how(?:'s|\s+is)\s+the\s+{_MESH})[\s?.!]*$", re.I)
MESH_LAST = re.compile(
    r"^\s*(?:did|has|was)\s+(?:my|the)\s+(?:last\s+)?mesh\s+(?:message|msg|text)\s+(?:go(?:ne)?|get|sent|delivered|make\s+it|been)\b[\w\s]*[?.!\s]*$", re.I)
SAYS_MESH = re.compile(r"\bmesh(?:tastic)?\b", re.I)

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
        self.mesh = MeshHub(settings.data_dir)
        self.agenda = Agenda(settings, http_factory)
        self.alerts = Alerts(settings, http_factory, mesh=self.mesh, agenda=self.agenda)
        self.lists = Lists(settings.data_dir / "lists.json")
        self.pc = PCHub(settings.pc_key, settings.data_dir)
        self.claude = Brain(settings, warn_login=settings.brain != "local", alerts=self.alerts, mesh=self.mesh,
                            agenda=self.agenda, lists=self.lists, pc=self.pc)
        self.memory = self.claude.memory
        self.local: LocalBrain | None = None
        self._http_factory = http_factory
        self._pending_cancel: tuple[str, str, float] | None = None   # printer, url, expiry (monotonic)
        self._pending_mesh: tuple[Draft, float] | None = None       # the message, expiry (monotonic)
        if settings.brain != "claude":
            tools = build_tools(settings, self.memory, client_factory=http_factory, alerts=self.alerts,
                                mesh=self.mesh, agenda=self.agenda, lists=self.lists, pc=self.pc)
            self.local = LocalBrain(settings, self.memory, tools, client_factory=http_factory)
        self.room = Room(settings, http_factory)
        self.voice: Voice | None = None
        if settings.voice_on:
            self.voice = Voice(settings, self.ask)
            self.alerts.on_alert = self._speak_alert
            self.room.say = self.voice.announce
        self._pending_clear: tuple[str, float] | None = None    # what "yes" empties: a list, or "" for all reminders; expiry
        self._pending_pc: tuple[Job, float] | None = None       # what "yes" does on the PC, expiry
        self._about_room = False        # the reply says who's in the room: that stays out of every model too
        self._private = False           # the reply holds what a PC command printed: keep it out of every model
        self._lock = asyncio.Lock()
        self._last_activity = 0.0
        self._claude_fresh = False      # next Claude call starts a new session
        self._since_claude: list[tuple[str, str]] = []   # exchanges Claude hasn't seen yet
        self.answered: Counter[str] = Counter()
        self.last_brain: str | None = None
        self.last_cost_usd: float | None = None
        self.last_seconds: float | None = None
        self.last_error: str | None = None

    def _speak_alert(self, kind: str, text: str) -> None:
        if self.voice and self.s.speak_alerts and kind != "mesh":      # strangers don't get to talk in your room
            self.voice.announce(text)
            self.room.alert(kind, text)

    # ---- helpers ---------------------------------------------------------------
    def _now(self) -> datetime:
        return datetime.now(ZoneInfo(self.s.timezone))

    def _stamp(self) -> str:
        return self._now().strftime("%A %B %-d %Y, %-I:%M %p %Z")

    def _instant(self, text: str) -> str | None:
        """Answers that need no model at all."""
        text = re.sub(r"[\s,]+(?:please|thanks|thank\s+you)[\s.!]*$", "", text, flags=re.I) or text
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
        for tier in (self.lists.answer, lambda t: timers.answer(t, self.alerts, self.s.timezone), self._reminder, self._calendar):
            answer = tier(text)
            if answer is not None:
                return answer
        m = REMEMBER.match(text)
        if m and not text.rstrip().endswith("?") and len(m.group(1)) > 3:
            note = self.memory.add(m.group(1).rstrip("."))
            return f"Got it. Saved as note {note.id}."
        return self._mesh_info(text) or everyday.answer(text, self._now())

    def _named_event(self, text: str) -> str | None:
        """"When is my dentist appointment", "move the dentist to 4": if there's an event by that name."""
        m = CAL_WHEN.match(text) or CAL_CANCEL.match(text) or CAL_MOVE.match(text)
        if not m:
            return None
        name = m.group("name")
        if not self.agenda.about(name):
            name = _KIND_OF_EVENT.sub("", name)
        if not self.agenda.about(name):
            return None
        if m.re is CAL_WHEN:
            return self.agenda.say_about(name)
        if m.re is CAL_CANCEL:
            return f"Removed: {self.agenda.describe(self.agenda.remove(name))}."
        w = parse_when(re.sub(r"^(?=\d{1,2}(?::\d\d)?\s*(?:[ap]\.?m\.?)?$)", "at ", m.group("when")), self._now())
        if (w.day is None and w.at is None) or w.rest:
            return None
        return f"Moved: {self.agenda.describe(self.agenda.move(name, w.day, w.at))}."

    def _calendar(self, text: str) -> str | None:
        if CAL_NEXT.match(text):
            return self.agenda.say_next()
        for pattern in CAL_READ:
            m = pattern.match(text)
            if m:
                week = "week" if re.search(r"\bmy\s+week\b", text, re.I) else ""
                span = parse_span(m.group("when") or week, self._now())
                if span is None and re.match(r"\s*am\s+i\b", text, re.I):
                    w = parse_when(m.group("when"), self._now())
                    if w.at and not w.rest:
                        return self.agenda.say_free(w.day or self._now().date(), w.at, w.minutes)
                return self.agenda.say(*span) if span else None
        try:
            named = self._named_event(text)
            if named:
                return named
            m = CAL_REMOVE.match(text)
            if m:
                return f"Removed: {self.agenda.describe(self.agenda.remove(m.group('id') or m.group('name')))}."
            m = CAL_ADD.match(text)
            if not m:
                return None
            named = bool(ON_CAL.search(m.group("rest")))
            if not named and m.group("verb").lower() != "schedule":
                return None
            w = parse_when(CAL_FILLER.sub("", ON_CAL.sub(" ", m.group("rest"))), self._now())
            if w.day is None and w.at is None:
                return "When is it? Say it again with a day, like \"add dentist to my calendar friday at 3\"." if named else None
            day = w.day
            if day is None:
                now = self._now()
                day = now.date() if w.at > now.time() else now.date() + timedelta(days=1)
            title = re.sub(r"^(?:an?|the|my)\s+", "", w.rest, flags=re.I)
            if w.part and title:
                title += f" ({w.part})"         # no exact time, so it's an all-day event that says when
            item = self.agenda.add(title, day, w.at, w.minutes)
        except AgendaError as e:
            return str(e)
        return f"Added: {self.agenda.describe(item)}."

    def _mesh_info(self, text: str) -> str | None:
        """Reading the mesh. No model sees it here, but it does join the conversation, hence the taint."""
        if MESH_READ.match(text):
            out = self.mesh.read_new()
        elif MESH_WHO.match(text):
            out = self.mesh.who()
        elif MESH_LAST.match(text):
            out = self.mesh.last_sent()
        else:
            return None
        self.mesh.tainted = True
        return out

    def _ask_to_send(self, draft: Draft) -> str:
        self._pending_mesh = (draft, time.monotonic() + CONFIRM_WINDOW_S)
        return self.mesh.question(draft)

    async def _mesh_send(self, text: str) -> str | None:
        """Sending on the mesh is never left to a model: you hear exactly what goes out, and to whom, first."""
        pending, self._pending_mesh = self._pending_mesh, None
        if pending and CONFIRM_SEND.match(text):
            draft, expiry = pending
            if time.monotonic() > expiry:
                return "That was more than a minute ago, so I didn't send it. Ask again if you still want to."
            return await self.mesh.send(draft)
        if not SAYS_MESH.search(text) or text.rstrip().endswith("?") and text.lower().startswith(("what", "how", "who")):
            return None
        try:
            m = MESH_REPLY.match(text)
            if m:
                return self._ask_to_send(self.mesh.prepare(self.mesh.last_sender(), m.group("what").strip(" \"")))
            for pattern in MESH_SEND:
                m = pattern.match(text)
                if m:
                    to = m.groupdict().get("to")
                    return self._ask_to_send(self.mesh.prepare(to if to else BROADCAST, m.group("what").strip(" \"")))
        except MeshError as e:
            return str(e)
        return None

    async def _print_pause(self, text: str) -> str | None:
        """Pausing and resuming can be undone, so no question first."""
        m = PAUSE_PRINT.match(text)
        if not m or not self.s.printers:
            return None
        wanted = (m.group("b") or m.group("a") or "").lower()
        if wanted in {"the", "this", "my", "current", "3d"}:
            wanted = ""
        hits = {n: u for n, u in self.s.printers.items() if not wanted or wanted in n or n in wanted}
        if not hits:
            return f"I don't know a printer called {wanted}. I know: {', '.join(self.s.printers)}."
        action = "pause" if m.group("do").lower() == "pause" else "resume"
        want_state = "printing" if action == "pause" else "paused"
        if len(hits) > 1:       # act on the one it can only mean
            ready = {}
            async with self._client() as client:
                for name, url in hits.items():
                    try:
                        st = await fetch_printer(client, url, self.s.moonraker_api_key)
                    except (httpx.HTTPError, KeyError, ValueError):
                        continue
                    if st.get("print_stats", {}).get("state") == want_state:
                        ready[name] = url
            if len(ready) != 1:
                return (f"Which one? {' and '.join(ready)} are both {want_state}." if ready
                        else f"Nothing is {want_state} right now.")
            hits = ready
        name, url = next(iter(hits.items()))
        async with self._client() as client:
            _, msg = await send_printer_command(client, name, url, self.s.moonraker_api_key, action)
        return msg

    def _reminder(self, text: str) -> str | None:
        if CANCEL_ALARM.match(text):
            hits = [r for r in self.alerts.reminders if r.text in timers.ALARMS]
            if len(hits) > 1:
                return "Which one? " + " ".join(f"Reminder {r.id} {timers.describe(r, self.s.timezone)}." for r in hits)
            if not hits:
                return "There's no alarm set."
            self.alerts.cancel(hits[0].id)
            return "Alarm cancelled."
        text = timers.as_reminder(text)
        return self._remind(text) or self._remind(timers.digits(text))      # "in twenty minutes" is "in 20 minutes"

    def _remind(self, text: str) -> str | None:
        if LIST_REMINDERS.match(text):
            rems = self.alerts.reminders
            if not rems:
                return "No reminders waiting."
            return " ".join(f"Reminder {r.id} {timers.describe(r, self.s.timezone)}." for r in rems)
        m = CANCEL_REMINDER.match(SPOKEN_NUMBER.sub(lambda n: str(_ONES.index(n.group(1).lower()) + 1), text))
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
            anything = REMIND_ANY.match(text)
            # "in the morning" is the next one there is
            said = re.sub(r"^in\s+the\s+(?=(?:morning|afternoon|evening)\b)", "this " if self._now().hour < 8 else "tomorrow ",
                          anything.group("rest"), flags=re.I) if anything else ""
            w = parse_when(said, self._now()) if anything else None
            if w and w.day is None and w.at and re.search(r"\b(?:noon|midnight)\b", said, re.I):
                w.day = self._now().date() + timedelta(days=w.at <= self._now().time())
            if w and w.day and (w.at or w.part or w.day > self._now().date()):     # "remind me friday to ...": 9 AM
                hour = {"afternoon": 14, "evening": 18, "tonight": 20, "night": 21}.get(w.part, 9)
                at = datetime.combine(w.day, w.at or datetime.min.time().replace(hour=hour), ZoneInfo(self.s.timezone))
                if at <= self._now():
                    return "That time has already passed."
                due, what = at.timestamp(), re.sub(r"^(?:to|that|about)\s+", "", w.rest, flags=re.I)
            elif m:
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
        return f"{'Alarm' if rem.text in timers.ALARMS else 'Reminder'} set {describe_due(rem.due, self.s.timezone)}: {rem.text}.{push}"

    def _clear(self, text: str) -> str | None:
        pending, self._pending_clear = self._pending_clear, None
        mine = [r for r in self.alerts.reminders if r.kind == "reminder"]
        if pending and CONFIRM.match(text):
            name, until = pending
            if time.monotonic() > until:
                return "That was more than a minute ago, so I didn't delete anything. Ask again if you still want to."
            if name:
                return self.lists.clear(name)
            for r in mine:
                self.alerts.cancel(r.id)
            return f"Deleted {len(mine)} reminder{'s' if len(mine) != 1 else ''}."
        name = self.lists.wants_clear(text)
        if name:
            n = len(self.lists.lists.get(name, []))
            if not n:
                return f"The {name} list is already empty."
            self._pending_clear = (name, time.monotonic() + CONFIRM_WINDOW_S)
            return f"Clear the {name} list, {n} thing{'s' if n != 1 else ''}? Say yes within a minute."
        if not CLEAR_REMINDERS.match(text):
            return None
        if not mine:
            return "No reminders waiting."
        self._pending_clear = ("", time.monotonic() + CONFIRM_WINDOW_S)
        return f"Delete {'all ' + str(len(mine)) + ' reminders' if len(mine) > 1 else 'your one reminder'}? Say yes within a minute."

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

    def _ask_pc(self, job: Job) -> str:
        self._pending_pc = (job, time.monotonic() + CONFIRM_WINDOW_S)
        return self.pc.question(job)

    async def _do_pc(self, job: Job) -> tuple[bool, str]:
        self._private = job.action == "run"
        return await self.pc.do(job)

    async def _pc_control(self, text: str) -> str | None:
        """Your PC, in plain words. Anything that could lose work, and every command, is asked about first."""
        pending, self._pending_pc = self._pending_pc, None
        if pending and CONFIRM_RUN.match(text):
            job, until = pending
            if time.monotonic() > until:
                return "That was more than a minute ago, so I didn't do it. Ask again if you still want to."
            return (await self._do_pc(job))[1]
        job = parse_pc(text)
        if job is None:
            return None
        named = bool(SAYS_PC.search(text)) or job.action == "run"
        if not self.pc.online and not named:
            return None         # "open the pod bay doors" is just conversation
        if job.action == "wake":
            return self.pc.wake()
        if job.action in ("maybe open", "open or run"):
            opened, said = await self._do_pc(Job("open", job.target))
            if opened or self.pc.why_not():
                return said
            if job.action == "maybe open":
                return None
            job = Job("run", job.target)
        try:
            self.pc.prepare(job.action, job.target)
        except PCError as e:
            return str(e)
        if job.action in ASK_FIRST:
            return self._ask_pc(job)
        return (await self._do_pc(job))[1]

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
        if self.mesh.draft is not None:     # a model drafted a mesh message: ask in our words, not the model's
            reply.reply, self.mesh.draft = self._ask_to_send(self.mesh.draft), None
        if self.pc.draft is not None:       # the same for something on the PC
            reply.reply, self.pc.draft = self._ask_pc(self.pc.draft), None
        self.answered[reply.brain] += 1
        self.last_brain = reply.brain
        self.last_cost_usd = reply.cost_usd
        self.last_seconds = reply.seconds
        self.last_error = reply.error
        self._last_activity = time.monotonic()
        reply.private = self._private
        said = "(ran it on the PC; what it printed was shown to the user only)" if self._private else \
            "(told the user what the room sensor sees)" if self._about_room else reply.reply
        if reply.brain == "claude":
            self._since_claude = []
        else:
            self._since_claude.append((user_text, said))
        if self.local and not reply.error:
            self.local.add_exchange(f"[{self._stamp()}] {user_text}", said)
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
        self.mesh.tainted = self.agenda.tainted = self.pc.tainted = False
        self._claude_fresh = True
        if self.local:
            self.local.reset()

    async def ask(self, user_text: str, new_conversation: bool = False, near: bool = True) -> Reply:
        """near: asked on the deck itself or over an encrypted link; see pc.is_near."""
        start = time.monotonic()
        try:
            return await self._ask(user_text, new_conversation, near)
        except OSError as e:
            if e.errno not in (errno.ENOSPC, errno.EROFS, errno.EDQUOT, errno.EACCES, errno.EIO):
                raise
            log.error("couldn't save: %s", e)
            why = {errno.ENOSPC: "the disk is full", errno.EDQUOT: "the disk is full", errno.EROFS: "the SD card has gone read-only, which "
                   "often means it's failing"}.get(e.errno, "the disk gave an error")
            return self._plain(f"I couldn't save that: {why}. It won't survive a restart.", "instant", start, False, error=f"disk: {e.strerror}")

    async def _ask(self, user_text: str, new_conversation: bool, near: bool = True) -> Reply:
        async with self._lock:
            start = time.monotonic()
            text = user_text.strip()
            expired = start - self._last_activity > self.s.session_timeout_min * 60
            new = new_conversation or expired
            if new:
                self._new_conversation()
            mode = self.s.brain
            self.mesh.draft = self.pc.draft = None
            self.pc.near, self.pc.mentioned, self._private = near, bool(ABOUT_PC.search(text)), False
            self._about_room = False

            # Things that need your "yes" work the same in every mode, and any other message drops the question.
            if REFUSE.match(text) and (self._pending_cancel or self._pending_mesh or self._pending_clear or self._pending_pc):
                sending_it = self._pending_mesh is not None
                self._pending_cancel = self._pending_mesh = None
                self._pending_clear = self._pending_pc = None
                return self._finish(self._plain("Okay, I didn't send it." if sending_it else "Okay, I left it alone.", "instant", start, new), text)
            confirmable = self._clear(text)
            printing = await self._print_cancel(text)
            if confirmable is None:
                confirmable = printing
            sending = await self._mesh_send(text)
            if confirmable is None:
                confirmable = sending
            on_pc = await self._pc_control(text) if confirmable is None else None
            if confirmable is None:
                confirmable = on_pc
            else:
                self._pending_pc = None
            if confirmable is not None:
                return self._finish(self._plain(confirmable, "instant", start, new), text)

            forced = FORCE_CLAUDE.match(text)
            if forced and mode == "claude":
                return self._finish(await self._claude(text, start, new), text)
            if forced:
                question = forced.group(1).strip() or text
                if mode == "local":
                    return self._finish(
                        self._plain("Claude is switched off right now, so it's just me. Ask away.",
                                    "instant", start, new), text)
                return self._finish(await self._claude(question, start, new, note="you asked for Claude"), text)

            instant = await self._print_pause(text)
            if instant is None:
                instant = self.room.answer(text)
                self._about_room = instant is not None
            if instant is None and MORNING.match(text):
                instant = await briefing(self.s, self.alerts, self.agenda, self.mesh, self._client, self.lists)
            if instant is None:
                instant = self._instant(text)
            if instant is not None:
                return self._finish(self._plain(instant, "instant", start, new), text)

            if mode == "claude":
                return self._finish(await self._claude(text, start, new), text)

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
                "mesh": self.mesh.status(),
                "calendar": self.agenda.status(),
                "pc": self.pc.status(),
                "room": self.room.status(),
                "voice": self.voice.status() if self.voice else None,
            }
        )
        idle = time.monotonic() - self._last_activity if self._last_activity else None
        st["session_active"] = idle is not None and idle <= self.s.session_timeout_min * 60 and (
            bool(self._since_claude) or st["session_active"] or bool(self.local and self.local.history)
        )
        st["idle_seconds"] = round(idle, 1) if idle is not None else None
        return st
