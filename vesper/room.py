"""Is anyone in the room? Asks the CYD Human Detector (github.com/notthepotato/CYD-Human-Detector), a radar on your Wi-Fi.

It only reads the detector's own status page, /api/status, so the detector needs nothing special and can't be changed
from here. Who came and went stays in memory: it isn't saved, isn't pushed to your phone, and no model sees it, so it
can't reach Claude.

A radar can lose someone who sits very still, so an empty room never keeps VESPER quiet. Alerts are always said on
time, and the ones that went off with nobody there are said again when someone comes in.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from datetime import datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

import httpx

from .config import Settings

log = logging.getLogger("vesper.room")

CHECK_S = 3.0
RETRY_S = 20.0              # while it can't be reached
REFUSED_S = 300.0           # after it turned our password down, doubling up to MAX_REFUSED_S: five wrong ones and it
MAX_REFUSED_S = 3600.0      # refuses everyone for a while, you included
FRESH_S = 15.0              # an answer older than this says nothing about now
EMPTY_S = 60.0              # nobody for this long: the room is empty, not just someone sitting still
GREET_AFTER_S = 15 * 60.0   # a trip to the kitchen isn't worth a hello
KEEP_MISSED_S = 12 * 3600.0
MAX_MISSED = 5
MAX_REPLY = 32_000


def ago(seconds: float) -> str:
    m = round(seconds / 60)
    if m < 1:
        return "just now"
    if m < 60:
        return f"{m} minute{'s' if m != 1 else ''} ago"
    h = round(m / 60)
    return f"about {h} hour{'s' if h != 1 else ''} ago" if h < 48 else f"{round(h / 24)} days ago"


class Room:
    def __init__(self, settings: Settings, http_factory: Callable[[], httpx.AsyncClient] | None = None,
                 clock: Callable[[], float] = time.time):
        self.s = settings
        self.url = settings.sensor_url
        self.say: Callable[[str], None] | None = None       # out loud; None without voice
        self.error = ""
        self._refused = 0                       # times in a row our password was turned down
        self._http_factory = http_factory
        self._clock = clock
        self._checked = 0.0                     # the last good answer
        self._watching_since = 0.0              # the start of an unbroken run of them
        self._seen: float | None = None         # someone was there
        self._present = False
        self._visits: list[tuple[float, float, int]] = []       # start, end, most people; newest first
        self._missed: deque[tuple[float, str, str]] = deque(maxlen=MAX_MISSED)      # when, kind, text
        self._hello = False                     # someone came back and hasn't been greeted yet

    # ---- asking the detector -----------------------------------------------------

    async def check(self, client: httpx.AsyncClient) -> None:
        auth = ("admin", self.s.sensor_password) if self.s.sensor_password else None
        try:
            r = await client.get(f"{self.url}/api/status", auth=auth)
            if r.status_code == 401:
                if auth:
                    self._refused += 1
                    raise ValueError("it didn't take the password. Run bash room.sh with the one on its screen, under Wi-Fi, Open on your phone, "
                                     "or your own if you set one")
                raise ValueError("it needs its password now. Run bash room.sh; the password is on its screen, under Wi-Fi, Open on your phone")
            if r.status_code == 403:
                raise ValueError("it only answers to its own name or IP address. Run bash room.sh with the address on its screen")
            if r.status_code != 200 or len(r.content) > MAX_REPLY:
                raise ValueError(f"it answered oddly (HTTP {r.status_code})")
            self._refused = 0
            self._take(r.json())
        except httpx.HTTPError:
            self._fail("can't reach it")
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            own = type(e) is ValueError
            self._fail(str(e) if own else "that isn't a Human Detector, or it's too old")

    @property
    def wait(self) -> float:
        """Seconds until the next question."""
        if self._refused:
            return min(REFUSED_S * 2 ** min(self._refused - 1, 10), MAX_REFUSED_S)
        return RETRY_S if self.error else CHECK_S

    def _fail(self, why: str) -> None:
        if why != self.error:
            log.warning("room sensor: %s", why)
        self.error = why

    def _take(self, st: dict[str, Any]) -> None:
        now = self._clock()
        present = st["present"] is True
        if st["radar"]["ok"] is not True:
            raise ValueError("its radar isn't answering")
        visits = []
        for v in st["history"]:
            start = now - float(v["ago"])
            visits.append((start, now if v["ongoing"] is True else start + float(v["duration"]), int(v["people"])))
        if self.error or now - self._checked > FRESH_S:
            self._watching_since = now          # what happened meanwhile is anyone's guess
        self.error = ""
        self._checked = now
        self._visits = visits
        if present:
            away = now - (self._seen if self._seen is not None else self._watching_since)
            if not self._present and away >= GREET_AFTER_S and now - self._watching_since >= GREET_AFTER_S:
                self._hello = True
            self._seen = now
        elif not self._present and self._seen is None:
            self._seen = max((end for _, end, _ in visits), default=None)
        self._present = present
        if present:
            self._welcome(now)

    @property
    def known(self) -> bool:
        return bool(self.url) and not self.error and self._checked > 0 and self._clock() - self._checked <= FRESH_S

    @property
    def empty(self) -> bool:
        """Surely nobody there. False when it can't tell."""
        now = self._clock()
        return (self.known and not self._present and now - self._watching_since >= EMPTY_S
                and (self._seen is None or now - self._seen >= EMPTY_S))

    # ---- when someone comes in ---------------------------------------------------

    def alert(self, kind: str, text: str) -> None:
        """Something was just said out loud. If nobody was there to hear it, it's worth saying again."""
        if self.empty:
            self._missed.append((self._clock(), kind, text))

    def _talking_hours(self, now: float) -> bool:
        first, last = self.s.greet_hours
        hour = datetime.fromtimestamp(now, ZoneInfo(self.s.timezone)).hour
        return first <= hour < last if first < last else hour >= first or hour < last

    def _welcome(self, now: float) -> None:
        if not (self._hello or self._missed):
            return
        if not self._talking_hours(now):
            self._hello = False         # no hello at 3 AM, or hours after you came in; what you missed can wait
            return
        keep = [(t, text) for t, kind, text in self._missed
                if now - t < (15 * 60 if kind == "calendar" else KEEP_MISSED_S)]    # "coming up" gets old quickly
        self._missed.clear()
        parts = ["Welcome back."] if self._hello and self.s.greet else []
        self._hello = False
        if keep:
            parts.append("While you were out: " + " ".join(f"{text.rstrip('.')}, {ago(now - t)}." for t, text in keep))
        if parts and self.say:
            self.say(" ".join(parts))

    # ---- answering ---------------------------------------------------------------

    def _count(self) -> int:
        """The most people seen at once this visit: the radar can hide one behind another."""
        return self._visits[0][2] if self._visits else 1

    def answer(self, text: str) -> str | None:
        now_q, been_q = IS_ANYONE.match(text), HAS_ANYONE.match(text)
        if not (now_q or been_q or HOW_MANY.match(text) or LAST_SEEN.match(text)):
            return None
        if not self.url:
            return "I don't have a room sensor yet. Run bash room.sh in my folder on the deck to connect one."
        if not self.known:
            return f"I can't tell: the room sensor isn't working right now ({self.error or 'no answer yet'})."
        now = self._clock()
        if been_q:
            return self._been(now)
        if self._present:
            n = self._count()
            yes = "No" if EMPTY_Q.search(text) else "Yes"
            here = f"{yes}, someone's in the room" if n <= 1 else f"{yes}, up to {n} people in the room"
            return here + (f". Since {self._time(self._visits[0][0], now)}." if self._visits else ".")
        if self._seen is None:
            return "I don't see anyone, and nobody's been there since the sensor started."
        return f"I don't see anyone. The last time was {ago(now - self._seen)}."

    def _time(self, t: float, now: float) -> str:
        tz = ZoneInfo(self.s.timezone)
        at, today = datetime.fromtimestamp(t, tz), datetime.fromtimestamp(now, tz).date()
        day = "" if at.date() == today else "yesterday at " if at.date() == today - timedelta(days=1) else at.strftime("%A at ")
        return day + at.strftime("%-I:%M %p")

    def _been(self, now: float) -> str:
        """Today's visits, from the detector's own short list."""
        tz = ZoneInfo(self.s.timezone)
        midnight = datetime.fromtimestamp(now, tz).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        today = [v for v in self._visits if v[1] >= midnight]
        if not today:
            return "Nobody that the sensor saw today." + (f" The last time was {self._time(self._seen, now)}." if self._seen else "")
        times = [self._time(start, now) for start, _, _ in today[:3]]
        more = "at least " if len(today) == len(self._visits) and len(today) > 3 else ""
        said = "once" if len(today) == 1 else f"{more}{len(today)} times"
        latest = "at" if len(today) == 1 else "most recently at"
        return f"Yes, {said} today, {latest} {times[0]}" + (f", and before that at {', '.join(times[1:])}." if times[1:] else ".")

    def status(self) -> dict[str, Any] | None:
        if not self.url:
            return None
        return {"online": self.known, "error": self.error or None, "present": self._present if self.known else None,
                "greet": self.s.greet}

    # ---- the loop ----------------------------------------------------------------

    async def run(self) -> None:
        if not self.url:
            return
        client = self._http_factory() if self._http_factory else httpx.AsyncClient(
            timeout=5.0, trust_env=False, follow_redirects=False)       # straight to the detector, nowhere else
        async with client:
            while True:
                try:
                    await self.check(client)
                except Exception:       # one odd answer mustn't end the watch
                    log.exception("room sensor")
                    self._fail("something went wrong reading it")
                await asyncio.sleep(self.wait)


_WHERE = r"(?:\s+(?:in\s+(?:my|the|this)\s+(?:bed)?room|(?:at\s+)?home|(?:in\s+)?here|there|around|by\s+the\s+deck))"
_WHO = r"(?:any(?:one|body)|some(?:one|body))"
IS_ANYONE = re.compile(rf"^\s*(?:is|are)\s+(?:there\s+)?{_WHO}{_WHERE}(?:\s+right\s+now|\s+now)?[\s?.!]*$|"
                       r"^\s*is\s+(?:my|the)\s+(?:bed)?room\s+empty(?:\s+right\s+now|\s+now)?[\s?.!]*$", re.I)
HOW_MANY = re.compile(rf"^\s*how\s+many\s+people\s+are(?:\s+there)?{_WHERE}(?:\s+right\s+now|\s+now)?[\s?.!]*$", re.I)
HAS_ANYONE = re.compile(rf"^\s*(?:has|did)\s+{_WHO}\s+(?:been{_WHERE}|(?:come|gone|been|go|walk(?:ed)?)\s+(?:in(?:to|side)?|to)\s+(?:my|the)\s+(?:bed)?room)"
                        r"(?:\s+today)?[\s?.!]*$", re.I)
LAST_SEEN = re.compile(rf"^\s*when\s+was\s+(?:the\s+last\s+time\s+)?{_WHO}(?:\s+was)?(?:\s+last)?{_WHERE}(?:\s+last)?[\s?.!]*$", re.I)
EMPTY_Q = re.compile(r"\bempty\b", re.I)
