"""Your calendar: events you tell VESPER about, plus the calendars you already keep on your phone.

VESPER's own events live in ~/.vesper/calendar.json. Google, iCloud and Outlook calendars come in as read-only
.ics links (VESPER_CALENDARS), fetched every 15 minutes and kept on disk, so they still work with no internet.
Those links are secrets: anyone who has one can read that calendar. They're never logged or shown.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time as _time
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

import httpx

from .config import Settings
from .mesh import clean
from .when import say_day, say_time

log = logging.getLogger("vesper.agenda")

REFRESH_S = 15 * 60
RETRY_S = 3 * 60
AHEAD_DAYS = 400            # how far repeating events are worked out
MAX_FEED_BYTES = 20_000_000
MAX_OWN = 1000
SAY_LIMIT = 8


class AgendaError(Exception):
    """Something to say out loud."""


@dataclass(frozen=True)
class Item:
    title: str
    start: datetime         # with the user's time zone; midnight for all-day events
    end: datetime
    all_day: bool = False
    where: str = ""
    calendar: str = ""      # which linked calendar; empty = VESPER's own
    id: int = 0             # only VESPER's own events can be removed


def parse_feed(raw: bytes, name: str, tz: ZoneInfo, first: date, last: date) -> list[Item]:
    """An .ics file as plain events between two days, repeats worked out."""
    import icalendar
    import recurring_ical_events

    def local(value: Any) -> tuple[datetime, bool]:
        if isinstance(value, datetime):
            return (value.astimezone(tz) if value.tzinfo else value.replace(tzinfo=tz)), False
        return datetime.combine(value, time(), tz), True

    out = []
    cal = icalendar.Calendar.from_ical(raw)
    for ev in recurring_ical_events.of(cal, skip_bad_series=True).between(first, last):
        if str(ev.get("STATUS", "")).upper() == "CANCELLED" or "DTSTART" not in ev:
            continue
        start, all_day = local(ev["DTSTART"].dt)
        if "DTEND" in ev:
            end = local(ev["DTEND"].dt)[0]
        elif "DURATION" in ev:
            end = start + ev["DURATION"].dt
        else:
            end = start + timedelta(days=1 if all_day else 0)
        out.append(Item(clean(ev.get("SUMMARY"), 120) or "(no title)", start, max(start, end), all_day,
                        clean(ev.get("LOCATION"), 80), name))
    return out


class Agenda:
    def __init__(self, settings: Settings, http_factory: Callable[[], httpx.AsyncClient] | None = None):
        self.s = settings
        self.tz = ZoneInfo(settings.timezone)
        self.path = settings.data_dir / "calendar.json"
        self._http_factory = http_factory
        self.own: list[Item] = self._load()
        self.feeds: dict[str, list[Item]] = {}
        self.errors: dict[str, str] = {}
        self._seen: dict[str, str] = {}         # feed -> what we last parsed
        self._next_refresh = 0.0
        self._alerted: set[tuple[str, str, datetime]] = set()
        self.tainted = False    # text from a linked calendar (invitations come from anyone) is in the conversation

    def now(self) -> datetime:
        return datetime.now(self.tz)

    # ---- VESPER's own events ------------------------------------------------------
    def _load(self) -> list[Item]:
        try:
            rows = json.loads(self.path.read_text())["events"]
        except FileNotFoundError:
            return []
        except (OSError, ValueError, KeyError, TypeError):
            log.warning("calendar.json can't be read; keeping it aside")
            try:
                self.path.replace(self.path.with_suffix(f".broken-{int(_time.time())}.json"))
            except OSError:
                pass
            return []
        out = []
        for r in rows:
            try:
                out.append(Item(str(r["title"]), datetime.fromisoformat(r["start"]).astimezone(self.tz),
                                datetime.fromisoformat(r["end"]).astimezone(self.tz), bool(r.get("all_day")), id=int(r["id"])))
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        rows = [{"id": i.id, "title": i.title, "start": i.start.isoformat(), "end": i.end.isoformat(),
                 "all_day": i.all_day} for i in self.own]
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"events": rows}, indent=1))
        tmp.replace(self.path)

    def add(self, title: str, day: date, at: time | None = None, minutes: int | None = None) -> Item:
        title = clean(title, 120)
        if not title:
            raise AgendaError("What should I call it?")
        if len(self.own) >= MAX_OWN:
            raise AgendaError("My calendar is full. Delete some old events first.")
        start = datetime.combine(day, at or time(), self.tz)
        if (day < self.now().date()) if at is None else (start < self.now() - timedelta(minutes=1)):
            raise AgendaError(f"{say_day(day, self.now().date()).capitalize()}{' at ' + say_time(at) if at else ''} "
                              "has already passed.")
        # end is wall-clock arithmetic on purpose: an all-day event ends at the next midnight, also across DST
        end = start + (timedelta(days=1) if at is None else timedelta(minutes=max(1, min(minutes or 60, 14 * 1440))))
        item = Item(title, start, end, at is None, id=max((i.id for i in self.own), default=0) + 1)
        self.own.append(item)
        self._save()
        return item

    def remove(self, which: str) -> Item:
        item = self.find(which)
        self.own.remove(item)
        self._save()
        return item

    def move(self, which: str, day: date | None, at: time | None) -> Item:
        """To another day, another time or both. What isn't said stays as it was."""
        item = self.find(which)
        length = item.end - item.start
        all_day = item.all_day and at is None
        start = datetime.combine(day or item.start.date(), at or item.start.time(), self.tz)
        if (start.date() < self.now().date()) if all_day else (start < self.now()):
            raise AgendaError("That time has already passed.")
        end = start + (timedelta(hours=1) if item.all_day and not all_day else length)
        moved = replace(item, start=start, end=end, all_day=all_day)
        self.own[self.own.index(item)] = moved
        self._save()
        return moved

    def about(self, name: str) -> list[Item]:
        """Upcoming events with this in their name, linked calendars included."""
        want = clean(name).lower()
        return [i for i in self.items() if i.end >= self.now() and want and want in i.title.lower()]

    def say_about(self, name: str) -> str | None:
        hits = self.about(name)
        if not hits:
            return None
        if any(i.calendar for i in hits[:3]):
            self.tainted = True
        return "; ".join(self.describe(i) for i in hits[:3]) + "."

    def say_free(self, day: date, at: time, minutes: int | None) -> str:
        a = datetime.combine(day, at, self.tz)
        b = a + timedelta(minutes=minutes or 60)
        hits = [i for i in self.items() if i.start < b and i.end > a]
        when = f"{say_day(day, self.now().date())} at {say_time(at)}"
        if not hits:
            return f"You're free {when}." + self._broken()
        if any(i.calendar for i in hits):
            self.tainted = True
        return f"Around {when} you have " + "; ".join(self.describe(i, day=False) for i in hits[:4]) + "."

    def find(self, which: str) -> Item:
        """By number, or by a name that fits exactly one of VESPER's own upcoming events."""
        which = which.strip()
        if which.isdigit():
            hits = [i for i in self.own if i.id == int(which)]
        else:
            want = clean(which).lower()
            coming = [i for i in self.own if i.end >= self.now()]
            hits = [i for i in coming if i.title.lower() == want] or [i for i in coming if want and want in i.title.lower()]
        if not hits:
            if any(which.lower() in i.title.lower() for f in self.feeds.values() for i in f) and not which.isdigit():
                raise AgendaError("That one is on a linked calendar, which I can only read. Delete it there.")
            raise AgendaError(f"I don't have an event {'number ' if which.isdigit() else 'called '}{clean(which, 60)}.")
        if len(hits) > 1:
            raise AgendaError("Which one? " + "; ".join(f"number {i.id}, {self.describe(i)}" for i in hits[:5]) + ".")
        return hits[0]

    # ---- linked calendars ---------------------------------------------------------------
    def _cache(self, name: str):
        return self.s.data_dir / "calendars" / (hashlib.sha256(name.encode()).hexdigest()[:16] + ".ics")

    async def refresh(self, force: bool = False) -> None:
        """Fetch linked calendars when it's time. Never raises."""
        if not self.s.calendars or (not force and _time.monotonic() < self._next_refresh):
            return
        self._next_refresh = _time.monotonic() + REFRESH_S
        first = self.now().date() - timedelta(days=1)
        for name, url in self.s.calendars.items():
            raw = None
            try:
                async with (self._http_factory() if self._http_factory else httpx.AsyncClient(timeout=20.0)) as client:
                    r = await client.get(url, follow_redirects=True)
                r.raise_for_status()
                raw = r.content
                if len(raw) > MAX_FEED_BYTES or b"BEGIN:VCALENDAR" not in raw[:2000]:
                    raw, self.errors[name] = None, "the link didn't return a calendar"
            except httpx.HTTPStatusError as e:
                self.errors[name] = f"HTTP {e.response.status_code}"
            except (httpx.HTTPError, httpx.InvalidURL) as e:
                self.errors[name] = type(e).__name__        # never the message: it can contain the secret link
            fetched = raw is not None
            if not fetched:
                self._next_refresh = _time.monotonic() + RETRY_S
                if name in self.feeds and self._seen.get(name, "").startswith(str(first)):
                    continue
                try:
                    raw = self._cache(name).read_bytes()        # offline: what we had last time
                except OSError:
                    continue
            mark = f"{first} {hashlib.sha256(raw).hexdigest()}"
            if self._seen.get(name) != mark:
                try:
                    self.feeds[name] = await asyncio.to_thread(parse_feed, raw, name, self.tz, first,
                                                               first + timedelta(days=AHEAD_DAYS))
                except Exception as e:      # other people's files; whatever is wrong in one mustn't stop the rest
                    log.warning("calendar %s can't be read (%s)", name, type(e).__name__)
                    self.errors[name] = "the calendar file can't be read"
                    continue
                self._seen[name] = mark
                if fetched:
                    self._store(name, raw)
            if fetched:
                self.errors.pop(name, None)

    def _store(self, name: str, raw: bytes) -> None:
        path = self._cache(name)
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp = path.with_suffix(".tmp")
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
                f.write(raw)
            tmp.replace(path)
        except OSError as e:
            log.warning("couldn't keep calendar %s on disk: %s", name, type(e).__name__)

    # ---- looking ---------------------------------------------------------------------------
    def items(self) -> list[Item]:
        every = self.own + [i for f in self.feeds.values() for i in f]
        return sorted(every, key=lambda i: (i.start, not i.all_day, i.title))

    def between(self, first: date, after_last: date) -> list[Item]:
        a, b = datetime.combine(first, time(), self.tz), datetime.combine(after_last, time(), self.tz)
        return [i for i in self.items() if i.start < b and (i.end > a or i.start >= a)]

    def describe(self, i: Item, day: bool = True) -> str:
        """'Dentist tomorrow at 3 PM'"""
        when = say_day(i.start.date(), self.now().date()) if day else ""
        clock = "all day" if i.all_day else f"at {say_time(i.start)}"
        return " ".join(x for x in (i.title, when, clock, f"({i.where})" if i.where else "") if x)

    def _broken(self) -> str:
        lost = [n for n in self.errors if n not in self.feeds]
        return f" I couldn't load {' or '.join(lost)}, so this may not be everything." if lost else ""

    def say(self, first: date, after_last: date, label: str) -> str:
        found = self.between(first, after_last)
        today = self.now().date()
        if first == today and label != "today":
            found = [i for i in found if i.end > self.now()]
        if any(i.calendar for i in found):
            self.tainted = True
        if not found:
            return f"Nothing on your calendar {label}." + self._broken()
        one_day = (after_last - first).days == 1
        parts, last_day = [], None
        for i in found[:SAY_LIMIT]:
            d = max(i.start.date(), first)
            head = "" if one_day or d == last_day else say_day(d, today).capitalize() + ": "
            last_day = d
            clock = "all day" if i.all_day or i.start.date() < first else say_time(i.start)
            parts.append(f"{head}{i.title}, {clock}" + (f", {i.where}" if i.where else ""))
        more = f"; and {len(found) - SAY_LIMIT} more" if len(found) > SAY_LIMIT else ""
        return f"{label[:1].upper() + label[1:]}: " + "; ".join(parts) + more + "." + self._broken()

    def next(self) -> Item | None:
        now = self.now()
        return next((i for i in self.items() if i.start > now and not i.all_day), None)

    def say_next(self) -> str:
        i = self.next()
        if i is None:
            return "Nothing coming up on your calendar." + self._broken()
        if i.calendar:
            self.tainted = True
        return f"Next up: {self.describe(i)}." + self._broken()

    # ---- heads-up before an event --------------------------------------------------------------
    def due(self) -> list[str]:
        """Events starting within the heads-up time that haven't been announced."""
        lead = self.s.calendar_alert_min
        if lead <= 0:
            return []
        now, out = self.now(), []
        self._alerted = {k for k in self._alerted if k[2] > now - timedelta(days=1)}
        for i in self.items():
            key = (i.calendar, i.title, i.start)
            if i.all_day or not now < i.start <= now + timedelta(minutes=lead) or key in self._alerted:
                continue
            self._alerted.add(key)
            mins = max(1, round((i.start - now).total_seconds() / 60))
            out.append(f"{i.title} in {mins} minute{'s' if mins != 1 else ''}, at {say_time(i.start)}"
                       + (f" ({i.where})" if i.where else ""))
        return out

    def status(self) -> dict[str, Any]:
        n = self.next()
        today = self.now().date()
        return {
            "today": len(self.between(today, today + timedelta(days=1))),
            "next": {"title": n.title, "start": n.start.timestamp()} if n else None,
            "linked": {name: self.errors.get(name, "ok") for name in self.s.calendars},
        }
