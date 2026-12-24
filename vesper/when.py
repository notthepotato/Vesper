"""Pulls a day, a time and a length out of the way people say them: "dentist friday at 3 for an hour".

Plain code, so adding to the calendar doesn't need a model, and a small model can pass on your words as they are.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

_DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
           "november", "december"]
_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
          "nine": 9, "ten": 10}
_NUM = r"(?:\d+(?:\.\d+)?|" + "|".join(_WORDS) + r")"
_DAY = "|".join(_DAYS) + "|mon|tues|tue|thurs|thur|thu|fri"
_MON = "|".join(_MONTHS) + "|jan|feb|mar|apr|jun|jul|aug|sept|sep|oct|nov|dec"
_T = r"(?:\d{1,2}(?::\d{2})?\s*(?:am|pm|a\.m\.|p\.m\.)(?![a-z])|\d{1,2}:\d{2}|noon|midnight)"
_LOOSE = rf"(?:{_T}|\d{{1,2}}(?!\s*(?:st|nd|rd|th|/|-|:|\d|min|hour|hr|day|week|month)))"

ISO = re.compile(r"\b(?:on\s+|for\s+)?(\d{4})-(\d{1,2})-(\d{1,2})\b", re.I)
SLASH = re.compile(r"\b(?:on\s+|for\s+)?(\d{1,2})/(\d{1,2})(?:/(\d{4}))?\b", re.I)
MONTH_DAY = re.compile(rf"\b(?:on\s+|for\s+)?(?:the\s+)?({_MON})\.?\s+(?:the\s+)?(\d{{1,2}})(?:st|nd|rd|th)?\b(?!:)(?:,?\s+(\d{{4}})\b)?", re.I)
DAY_MONTH = re.compile(rf"\b(?:on\s+|for\s+)?(?:the\s+)?(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({_MON})\b(?:,?\s+(\d{{4}})\b)?", re.I)
NTH = re.compile(r"\b(?:on\s+|for\s+)?the\s+(\d{1,2})(?:st|nd|rd|th)\b", re.I)
IN_DAYS = re.compile(rf"\bin\s+({_NUM})\s+(day|week)s?\b", re.I)
_PART = r"(?:\s+(morning|afternoon|evening|night)\b)?"
RELATIVE = re.compile(rf"\b(?:on\s+|for\s+)?(the\s+day\s+after\s+tomorrow|today|tonight|tomorrow|this(?=\s+(?:morning|afternoon|evening)\b))\b{_PART}", re.I)
# "wed", "sat" and "sun" are words too ("call Sun City"), so they need an "on" or "this" in front
WEEKDAY = re.compile(rf"\b(?:on\s+|for\s+)?(?:(this|next|coming)\s+)?({_DAY}|(?<=on )(?:wed|sat|sun)|"
                     rf"(?<=this )(?:wed|sat|sun)|(?<=next )(?:wed|sat|sun))\b{_PART}", re.I)
PART = re.compile(r"(?<!\bgood )\b(?:in\s+the\s+)?(morning|afternoon|evening|night)\b", re.I)
RANGE = re.compile(rf"\b(?:from\s+|at\s+|between\s+)?({_LOOSE})\s*(?:-|to|until|till|and)\s*({_T})", re.I)
FROM_TO = re.compile(rf"\b(?:from|between)\s+({_LOOSE})\s*(?:-|to|until|till|and)\s*({_LOOSE})(?![\w])", re.I)     # "from 2 to 3"
AT = re.compile(rf"\b(?:at|by)\s+({_LOOSE})(?![\w])", re.I)
BARE = re.compile(rf"(?<![\w:/-])({_T})(?![\w])", re.I)
LENGTH = re.compile(rf"\bfor\s+(?:(half\s+an\s+hour)|({_NUM})(\s+and\s+a\s+half)?\s*(hours?|hrs?|h|minutes?|mins?|m)\b)", re.I)


@dataclass
class When:
    day: date | None = None
    at: time | None = None
    minutes: int | None = None
    part: str = ""          # "tomorrow morning", "tonight": said with the day, and there's no time
    rest: str = ""          # what's left of the sentence once the date and time are taken out


def _number(s: str) -> float:
    return _WORDS[s.lower()] if s.lower() in _WORDS else float(s)


def _index(names: list[str], word: str) -> int:
    return next(i for i, n in enumerate(names) if n.startswith(word.lower()[:3]))


def _clock(s: str, part: str = "", like: str = "") -> time | None:
    """'3', '3:30', '3pm', '15:00', 'noon'. With no am/pm: the part of the day if given, else waking hours."""
    s = s.strip().lower().replace(".", "")
    if s in {"noon", "midnight"}:
        return time(12 if s == "noon" else 0)
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", s)
    if not m:
        return None
    hour, minute, half = int(m.group(1)), int(m.group(2) or 0), m.group(3) or like
    if minute > 59 or hour > 23:
        return None
    if half:
        if not 1 <= hour <= 12:
            return None
        return time(hour % 12 + (12 if half == "pm" else 0), minute)
    if 1 <= hour <= 12 and not s.startswith("0"):
        if part == "morning":
            hour %= 12
        elif part in {"afternoon", "evening", "night"}:
            hour = hour % 12 + 12 if not (part == "night" and hour == 12) else 0
        elif hour < 7:
            hour += 12          # nobody says "at 3" and means 3 AM
    return time(hour, minute)


def _date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _upcoming(month: int, day: int, year: str | None, today: date) -> date | None:
    if year:
        return _date(int(year), month, day)
    for y in range(today.year, today.year + 9):      # Feb 29 may be a few years off
        d = _date(y, month, day)
        if d and d >= today:
            return d
    return None


def parse_when(text: str, now: datetime) -> When:
    """Everything it can find; `rest` is the remaining words."""
    w = When(rest=text)
    today = now.date()

    def take(pattern: re.Pattern[str]) -> re.Match[str] | None:
        m = pattern.search(w.rest)
        if m:
            w.rest = w.rest[: m.start()] + " " + w.rest[m.end():]
        return m

    if m := take(LENGTH):
        if m.group(1):
            w.minutes = 30
        else:
            n = _number(m.group(2)) + (0.5 if m.group(3) else 0)
            w.minutes = max(1, round(n * (60 if m.group(4).lower().startswith("h") else 1)))

    if m := take(ISO):
        w.day = _date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    elif m := take(MONTH_DAY):
        w.day = _upcoming(_index(_MONTHS, m.group(1)) + 1, int(m.group(2)), m.group(3), today)
    elif m := take(DAY_MONTH):
        w.day = _upcoming(_index(_MONTHS, m.group(2)) + 1, int(m.group(1)), m.group(3), today)
    elif m := take(SLASH):
        w.day = _upcoming(int(m.group(1)), int(m.group(2)), m.group(3), today)
    elif m := take(IN_DAYS):
        w.day = today + timedelta(days=round(min(_number(m.group(1)), 3000) * (7 if m.group(2).lower() == "week" else 1)))
    elif m := take(NTH):
        y, mo = today.year, today.month
        for _ in range(13):
            d = _date(y, mo, int(m.group(1)))
            if d and d >= today:
                w.day = d
                break
            y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
    part = ""
    if m := take(RELATIVE):
        word = m.group(1).lower()
        w.day = w.day or today + timedelta(days=2 if "after" in word else 1 if word == "tomorrow" else 0)
        part = "night" if word == "tonight" else (m.group(2) or "").lower()
        w.part = "tonight" if word == "tonight" else part
    elif w.day is None and (m := take(WEEKDAY)):
        ahead = (_index(_DAYS, m.group(2)) - today.weekday()) % 7 or 7
        if (m.group(1) or "").lower() == "next" and ahead < 7 - today.weekday():
            ahead += 7          # "next Friday" on a Tuesday: not the one in three days
        w.day = today + timedelta(days=ahead)
        w.part = part = (m.group(3) or "").lower()

    if m := take(RANGE):
        end_half = re.search(r"([ap])\.?m", m.group(2), re.I)
        half = end_half.group(1).lower() + "m" if end_half else ""
        end = _clock(m.group(2))
        explicit = re.search(r"[ap]\.?m|noon|midnight|\d\d:|^0", m.group(1), re.I)
        w.at = _clock(m.group(1)) if explicit else _clock(m.group(1), like=half)
        if w.at and end:
            mins = (end.hour - w.at.hour) * 60 + end.minute - w.at.minute
            if mins <= 0 and not explicit and half == "pm":      # "11 to 1pm" starts in the morning
                w.at = _clock(m.group(1), like="am")
                mins = (end.hour - w.at.hour) * 60 + end.minute - w.at.minute
            w.minutes = mins if mins > 0 else mins + 24 * 60
    elif m := take(FROM_TO):
        w.at, end = _clock(m.group(1), part), _clock(m.group(2), part)
        if w.at and end:
            mins = (end.hour - w.at.hour) * 60 + end.minute - w.at.minute
            w.minutes = mins if mins > 0 else mins + 12 * 60 if mins > -12 * 60 else mins + 24 * 60      # "6 to 8" in the evening
    else:
        m = take(AT) or take(BARE)
        p = PART.search(w.rest) if m else None
        if p:
            w.rest = w.rest[: p.start()] + " " + w.rest[p.end():]
            part = p.group(1).lower()
        if m:
            w.at = _clock(m.group(1), part)
    if w.at:
        w.part = ""
    w.rest = re.sub(r"\s+", " ", w.rest).strip(" ,.;:!-")
    w.rest = re.sub(r"(?:\s+(?:on|at|for|from|in))+$", "", w.rest, flags=re.I)
    return w


def parse_span(phrase: str, now: datetime) -> tuple[date, date, str] | None:
    """'today', 'this week', 'the weekend', 'friday', 'jan 5' -> (first day, day after the last, how to say it)."""
    p = re.sub(r"[?.!,]", " ", phrase.lower())
    p = re.sub(r"\s+", " ", p).strip()
    today = now.date()
    monday = today - timedelta(days=today.weekday())
    if p in {"", "today", "for today", "tonight"}:
        return today, today + timedelta(days=1), "today"
    p = re.sub(r"^(?:for|on|over|during|in)\s+", "", p)
    if p in {"this week", "the week", "week", "the rest of the week"}:
        return today, monday + timedelta(days=7), "this week"
    if p == "next week":
        return monday + timedelta(days=7), monday + timedelta(days=14), "next week"
    if p in {"this weekend", "the weekend", "weekend"}:
        return max(today, monday + timedelta(days=5)), monday + timedelta(days=7), "this weekend"
    if p in {"this month", "the month"}:
        first = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
        return today, first, "this month"
    w = parse_when(p, now)
    if w.day is None or w.at or re.sub(r"\b(?:morning|afternoon|evening|night)\b", "", w.rest).strip():
        return None
    return w.day, w.day + timedelta(days=1), say_day(w.day, today)


def say_day(d: date, today: date) -> str:
    n = (d - today).days
    if n in (0, 1):
        return ("today", "tomorrow")[n]
    fmt = "%A" if 1 < n < 7 else "%A, %B %-d" if abs(n) < 300 else "%A, %B %-d %Y"
    return d.strftime(fmt)


def say_time(t: datetime | time) -> str:
    return t.strftime("%-I:%M %p").replace(":00", "")
