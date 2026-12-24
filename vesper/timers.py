"""Timers, repeating reminders and snooze, understood by plain code: "set a pizza timer for ten minutes",
"remind me every weekday at 8 to take my vitamins", "snooze". No model involved.

A timer is a reminder with kind "timer", so it's saved, survives a restart and rings like any other.
"""

from __future__ import annotations

import re
import time
from calendar import monthrange
from datetime import date, datetime, timedelta
from datetime import time as clock
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from .when import DAY_MONTH, MONTH_DAY, parse_when

if TYPE_CHECKING:
    from .alerts import Alerts, Reminder

SNOOZE_MIN = 10
SNOOZE_WINDOW_S = 30 * 60       # "snooze" only means the alert that just went off
MIN_EVERY_S = 5 * 60
MAX_S = 60 * 86400

# ---- spoken numbers and lengths ----------------------------------------------------------
_SMALL = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
    "seventeen eighteen nineteen".split())}
_TENS = {w: (i + 2) * 10 for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split())}
_UNIT = r"(?:hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s|days?)(?![a-z])"
_WORDNUM = rf"(?:(?:{'|'.join(_TENS)})(?:[\s-](?:{'|'.join(list(_SMALL)[1:10])}))?|{'|'.join(_SMALL)})"
_DIGITS = [
    (re.compile(r"\bhalf\s+an?\s+hour\b", re.I), "30 minutes"),
    (re.compile(r"\bhalf\s+a\s+minute\b", re.I), "30 seconds"),
    (re.compile(r"\b(?:a\s+)?quarter\s+of\s+an\s+hour\b", re.I), "15 minutes"),
    (re.compile(r"\ban?\s+(hour|minute)\s+and\s+a\s+half\b", re.I), r"1.5 \1s"),
]
LENGTH = re.compile(rf"\b\d+(?:\.\d+)?[\s-]*{_UNIT}(?:[\s,]*(?:and\s+)?\d+(?:\.\d+)?[\s-]*{_UNIT})*", re.I)


def digits(text: str) -> str:
    """'ten minutes' -> '10 minutes', 'an hour and a half' -> '1.5 hours'. Only numbers that count time change."""
    for pattern, new in _DIGITS:
        text = pattern.sub(new, text)

    def number(m: re.Match[str]) -> str:
        return str(sum(_TENS.get(w, _SMALL.get(w, 0)) for w in re.split(r"[\s-]+", m.group(1).lower())))
    text = re.sub(rf"\b({_WORDNUM})(?=(?:\s+and\s+a\s+half)?[\s-]+{_UNIT})", number, text, flags=re.I)
    text = re.sub(r"\b(\d+)\s+and\s+a\s+half[\s-]+(?=hours?|minutes?)", r"\1.5 ", text, flags=re.I)
    return re.sub(r"\ban?\s+(?=(?:hour|minute|second)\b)", "1 ", text, flags=re.I)


def seconds(text: str) -> float:
    unit = {"h": 3600, "m": 60, "s": 1, "d": 86400}
    return sum(float(n) * unit[u[0].lower()] for n, u in re.findall(rf"(\d+(?:\.\d+)?)[\s-]*({_UNIT})", text, re.I))


def say_length(secs: float) -> str:
    left, parts = int(round(secs)), []
    for size, name in ((86400, "day"), (3600, "hour"), (60, "minute"), (1, "second")):
        n, left = divmod(left, size)
        if n:
            parts.append(f"{n} {name}{'s' if n != 1 else ''}")
    return " and ".join(parts[:2]) or "0 seconds"       # "1 hour and 5 minutes": nobody needs the seconds too


# ---- repeats -------------------------------------------------------------------------------
# Kept as weekday digits ("01234" is Monday to Friday), "s7200" for every two hours, "m1" for the first of every
# month or "y0605" for every June 5.
_DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_DAY = "(?:" + "|".join(_DAYS) + ")s?"
EVERY_DAY = re.compile(
    rf"\b(?:(?:every|each)\s+(?:(?:single\s+)?(?P<part>day|morning|afternoon|evening|night|weekday|weekend)|"
    rf"(?P<days>{_DAY}(?:(?:\s*,\s*|\s+)(?:and\s+)?{_DAY})*)(?:\s+(?P<when>morning|afternoon|evening|night))?)\b|(?P<daily>daily)\b)", re.I)
_ORD = r"(?P<{0}>first|last(?:\s+day)?|\d{{1,2}}(?:st|nd|rd|th))"
EVERY_MONTH = re.compile(
    r"\b(?:(?:on\s+)?the\s+" + _ORD.format("a") + r"(?:\s+day)?\s+of\s+(?:every|each|the)\s+month|"
    r"(?:(?:every|each)\s+month|monthly)(?:\s+on\s+the\s+" + _ORD.format("b") + r"(?:\s+day)?(?:\s+of\s+the\s+month)?)?)\b", re.I)
EVERY_YEAR = re.compile(r"\b(?:(?:every|each)\s+year|yearly|annually)\b", re.I)
EVERY_SPAN = re.compile(rf"\b(?:every|each)\s+(?P<span>(?:\d+(?:\.\d+)?[\s-]*)?(?:hours?|minutes?|mins?))\b", re.I)
_PART_AT = {"morning": clock(9), "afternoon": clock(14), "evening": clock(18), "night": clock(21)}


def repeat_days(text: str) -> str | None:
    """'daily', 'weekdays', 'monday and thursday' -> weekday digits; None if it isn't that."""
    t = text.lower().strip()
    fixed = {"daily": "0123456", "day": "0123456", "everyday": "0123456", "weekdays": "01234", "weekday": "01234",
             "weekends": "56", "weekend": "56"}
    t = re.sub(r"^(?:every|each)\s+", "", t)
    if t in fixed:
        return fixed[t]
    words = [w.rstrip("s") for w in re.findall(r"[a-z]+", t) if w != "and"]
    if not words or any(w not in _DAYS for w in words):
        return None
    return "".join(sorted({str(_DAYS.index(w)) for w in words}))


def nth(n: int) -> str:
    return f"{n}{'th' if 10 < n % 100 < 14 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def falls_on(repeat: str, d: date) -> bool:
    """Weekday digits, "m15" (the 15th of every month, or its last day if that comes first) or "y0605" (June 5)."""
    if repeat[0] in "my":
        day = int(repeat[1:] if repeat[0] == "m" else repeat[3:5])
        return d.day == min(day, monthrange(d.year, d.month)[1]) and (repeat[0] == "m" or d.month == int(repeat[1:3]))
    return str(d.weekday()) in repeat


def say_repeat(repeat: str) -> str:
    if repeat.startswith("m"):
        return "every month on the " + ("last day" if repeat == "m31" else nth(int(repeat[1:])))
    if repeat.startswith("y"):
        return f"every year on {date(2000, int(repeat[1:3]), int(repeat[3:5])).strftime('%B %-d')}"
    if repeat.startswith("s"):
        return "every " + re.sub(r"^1 (?=hour$|minute$)", "", say_length(float(repeat[1:])))
    named = {"0123456": "every day", "01234": "every weekday", "56": "every weekend day"}
    return named.get(repeat) or "every " + " and ".join(_DAYS[int(d)].capitalize() for d in repeat)


def next_due(due: float, repeat: str, now: float, tz: ZoneInfo) -> float:
    """The first time after `now`. On the wall clock, so 9 AM stays 9 AM when the clocks change."""
    if repeat.startswith("s"):
        every = max(MIN_EVERY_S, float(repeat[1:]))
        return due + every * (max(0, int((now - due) // every)) + 1)
    at = datetime.fromtimestamp(due, tz)
    day = max(at.date(), datetime.fromtimestamp(now, tz).date())
    for n in range(368):
        d = day + timedelta(days=n)
        t = datetime.combine(d, at.time(), tz).timestamp()
        if falls_on(repeat, d) and t > max(now, due):
            return t
    raise ValueError(f"bad repeat {repeat!r}")


def first_due(repeat: str, at: clock, now: datetime) -> float:
    for n in range(368):
        d = now.date() + timedelta(days=n)
        t = datetime.combine(d, at, now.tzinfo)
        if falls_on(repeat, d) and t > now:
            return t.timestamp()
    raise ValueError(f"bad repeat {repeat!r}")


# ---- what you say --------------------------------------------------------------------------
_PLEASE = r"^\s*(?:(?:please|can\s+you|could\s+you)\s+)?"
TIMER_SET = re.compile(_PLEASE + r"(?:(?:set|start|make|create|begin|run|give\s+me)\s+(?:up\s+)?)(?P<rest>.*\btimer\b.*?)[\s.!?]*$", re.I)
TIMER_BARE = re.compile(rf"^\s*(?:timer\s+(?:for\s+)?(?P<a>{LENGTH.pattern})|(?P<b>{LENGTH.pattern})\s+timer)[\s.!]*$", re.I)
ONLY_LENGTH = re.compile(rf"^\s*(?:(?:make\s+it|for|about)\s+)?(?P<len>{LENGTH.pattern})[\s.!]*$", re.I)       # "for how long?"
TIMER_LEFT = re.compile(
    r"^\s*(?:how\s+(?:much\s+time|much|long|many\s+minutes)(?:'s|\s+is|\s+are|\s+do\s+i\s+have|\s+does)?\s*(?:left|remaining|to\s+go|have\s+left)?"
    r"(?:\s+(?:left|remaining))?(?:\s+(?:on|in|for|is|does))?(?:\s+(?:the|my))?(?P<a>(?:\s+[\w-]+)*?)\s*(?P<word>timers?)?(?:\s+(?:left|have\s+left|got\s+left))?|"
    r"(?:what(?:'s|\s+is|\s+are)|check|show|list|any)\s+(?:the\s+|my\s+|on\s+the\s+)*(?P<b>(?:[\w-]+\s+)*?)(?P<word2>timers?)(?:\s+(?:at|running|set))?|"
    r"time\s+left)[\s.!?]*$", re.I)
TIMER_STOP = re.compile(
    _PLEASE + r"(?:cancel|stop|delete|remove|clear|end|kill|turn\s+off)\s+(?P<all>all\s+)?(?:of\s+)?(?:the\s+|my\s+)?(?P<name>(?:[\w-]+\s+)*?)timer(?P<s>s?)[\s.!]*$", re.I)
TIMER_ADD = re.compile(
    _PLEASE + rf"add\s+(?:another\s+)?(?P<len>{LENGTH.pattern})(?:\s+more)?\s+(?:to|on|onto)\s+(?:the\s+|my\s+)?(?P<name>(?:[\w-]+\s+)*?)timer[\s.!]*$", re.I)
SNOOZE = re.compile(
    rf"^\s*(?:snooze(?:\s+(?:it|that|this))?|remind\s+me\s+again)(?:\s+(?:for|in)?\s*(?P<len>{LENGTH.pattern})|\s+later)?[\s.!]*$", re.I)
REMIND = re.compile(_PLEASE + r"(?:set\s+(?:a\s+)?reminder(?:\s+for\s+me)?|remind\s+me)\s+(?P<rest>.+?)\s*$", re.I | re.S)
CANCEL_NAMED = re.compile(_PLEASE + r"(?:cancel|delete|remove|stop)\s+(?:the\s+|my\s+)?(?P<name>(?!next\b|last\b|all\b)[\w' -]+?)\s+reminder[\s.!]*$", re.I)
ALARMS = ("wake up", "alarm")        # what as_reminder calls them
ALARM = re.compile(_PLEASE + r"(?:wake\s+me(?:\s+up)?\s+(?P<wake>(?:at|in|tomorrow|every|on)\b.+?)|(?:set|make|create)\s+(?:an?\s+|my\s+)?alarm\s+(?P<alarm>(?:for|at|in|tomorrow|every|on)\b.+?))[\s.!]*$", re.I)
WHICH_TIMERS = re.compile(r"^\s*(?:what|which)\s+timers\s+(?:are|do\s+i\s+have)\b[\w\s]*[?.!\s]*$", re.I)
CHANGE = re.compile(
    _PLEASE + r"(?:change|move|push|reschedule|set)\s+(?:back\s+)?(?:the\s+|my\s+)?(?:reminder\s+(?:number\s+)?(?P<id>\d+)|(?P<alarm>alarm)|"
    r"(?P<name>(?!an?\b)[\w' -]+?)\s+reminder)\s+(?:to|for)\s+(?P<when>.+?)[\s.!]*$", re.I)
_FILLER = re.compile(r"\b(?:a|an|the|my|me|new|another|timer|for|of|called|named|to|please|minute|length)\b", re.I)


def describe(r: "Reminder", tz: str) -> str:
    """'at 9:00 AM, every day: take vitamins'"""
    from .tools import describe_due
    return describe_due(r.due, tz) + (f", {say_repeat(r.repeat)}" if r.repeat else "") + f": {r.text}"


def _timers(alerts: "Alerts", name: str = "") -> list["Reminder"]:
    all_ = [r for r in alerts.reminders if r.kind == "timer"]
    name = digits(name.strip().lower())
    return [r for r in all_ if name in r.text.lower()] if name else all_


def _title(r: "Reminder") -> str:
    return r.text if r.text.endswith("timer") else f"{r.text} timer"


def _left(r: "Reminder") -> str:
    return f"{say_length(max(1, r.due - time.time()))} left on the {_title(r)}"


def as_reminder(text: str) -> str:
    """"Set an alarm for 6:30 tomorrow" and "wake me up at 7" are reminders in other words."""
    m = ALARM.match(text)
    if not m:
        return text
    when = m.group("wake") or m.group("alarm")
    # nobody wakes up at 7 PM: a bare hour means the morning, unless it's an alarm for some time today
    if m.group("wake") or re.search(rf"\b(?:tomorrow|every|weekdays?|{'|'.join(_DAYS)})\b", when, re.I):
        when = re.sub(r"(?<![\d:])((?:[4-9]|1[01])(?::\d\d)?)(?![\d:]|\s*(?:[ap]\.?m|hours?|min|in\s+the\s+(?:after|eve)|tonight))", r"\1 am", when, count=1, flags=re.I)
    when = re.sub(r"^(?:for|at)?\s*(?=\d)", "" if re.match(r"(?:for\s+)?\d[\d:]*\s*(?:hours?|min)", when, re.I) else "at ", when)
    if re.match(LENGTH.pattern, when, re.I):
        when = "in " + when
    return f"remind me {when} to {'wake up' if m.group('wake') else 'alarm'}"


def answer(text: str, alerts: "Alerts", tz: str) -> str | None:
    """The reply, or None if this isn't about a timer, a repeat or a snooze."""
    said = as_reminder(digits(text))
    return _timer(said, alerts) or _snooze(said, alerts, tz) or _change(said, alerts, tz) or _repeat(said, alerts, tz) or _cancel_named(said, alerts)


def _timer(text: str, alerts: "Alerts") -> str | None:
    asked, alerts.asked_length = alerts.asked_length, 0.0
    if asked and time.monotonic() - asked < 60 and (m := ONLY_LENGTH.match(text)):
        text = f"set a {m.group('len')} timer"
    if m := TIMER_ADD.match(text):
        hits = _timers(alerts, m.group("name"))
        if len(hits) != 1:
            return _which(hits, alerts)
        alerts.move(hits[0], hits[0].due + seconds(m.group("len")))
        return f"Done, {_left(hits[0])}."
    if m := TIMER_STOP.match(text):
        hits = _timers(alerts, m.group("name"))
        if len(hits) > 1 and not (m.group("all") or m.group("s")):
            return _which(hits, alerts)
        if not hits:
            return _which(hits, alerts)
        for r in hits:
            alerts.cancel(r.id)
        return f"Stopped the {_title(hits[0])}." if len(hits) == 1 else f"Stopped {len(hits)} timers."
    if WHICH_TIMERS.match(text):
        text = "show my timers"
    if m := TIMER_LEFT.match(text):
        word, name = m.group("word") or m.group("word2"), (m.group("a") or m.group("b") or "").strip()
        running = _timers(alerts)
        # without the word "timer" it may be about a print, so only when a timer is all it can mean
        if word or (running and not name):
            hits = _timers(alerts, name)
            return ". ".join(_left(r)[:1].upper() + _left(r)[1:] for r in hits) + "." if hits else _which(hits, alerts)
        return None
    m = TIMER_SET.match(text)
    bare = None if m else TIMER_BARE.match(text)
    if not m and not bare:
        return None
    rest = m.group("rest") if m else (bare.group("a") or bare.group("b"))
    span = LENGTH.search(rest)
    name = _FILLER.sub(" ", LENGTH.sub(" ", rest))
    name = re.sub(r"\s+", " ", name).strip(" ,.-")
    if not span and (bare_number := re.fullmatch(rf"(\d{{1,3}}|{_WORDNUM})", name, re.I)):      # "set a timer for five"
        rest, name = digits(f"{bare_number.group(1)} minutes"), ""
        span = LENGTH.search(rest)
    if not span:
        if name:
            return None
        alerts.asked_length = time.monotonic()
        return "For how long?"
    secs = seconds(span.group(0))
    if not 1 <= secs <= MAX_S:
        return "Timers can be from a second to 60 days."
    try:
        r = alerts.add(time.time() + secs, name or re.sub(r"s$", "", say_length(secs)) + " timer", kind="timer")
    except ValueError as e:
        return str(e).capitalize() + "."
    return f"{_title(r).capitalize() if name else 'Timer'} set for {say_length(secs)}."


def _which(hits: list["Reminder"], alerts: "Alerts") -> str:
    running = hits or _timers(alerts)
    if not running:
        return "No timers running."
    names = "; ".join(_left(r) for r in running)
    return (f"Which one? {names}." if hits else f"I don't have that one. {names[:1].upper() + names[1:]}.")


def _snooze(text: str, alerts: "Alerts", tz: str) -> str | None:
    m = SNOOZE.match(text)
    if not m:
        return None
    if not alerts.last_fired or time.time() - alerts.last_fired[1] > SNOOZE_WINDOW_S:
        return "Nothing to snooze."
    r = alerts.last_fired[0]
    secs = seconds(m.group("len")) if m.group("len") else SNOOZE_MIN * 60
    alerts.last_fired = None
    try:
        alerts.add(time.time() + min(max(secs, 1), MAX_S), r.text, kind=r.kind)
    except ValueError as e:
        return str(e).capitalize() + "."
    return f"Okay, again in {say_length(secs)}: {r.text}."


def _repeat(text: str, alerts: "Alerts", tz: str) -> str | None:
    m = REMIND.match(text)
    if not m:
        return None
    rest, now = m.group("rest"), datetime.now(ZoneInfo(tz))
    if e := EVERY_SPAN.search(rest):
        span = e.group("span")
        secs = seconds(span if span[0].isdigit() else "1 " + span)
        if not MIN_EVERY_S <= secs <= MAX_S:
            return "The shortest repeat I do is every 5 minutes." if secs < MIN_EVERY_S else None
        due, repeat, what = time.time() + secs, f"s{secs:.0f}", rest[: e.start()] + " " + rest[e.end():]
        if parse_when(what, now).at:
            return None             # "every 2 hours from 9 to 5": more than this understands
    elif e := EVERY_MONTH.search(rest):
        said = (e.group("a") or e.group("b") or nth(now.day)).lower()
        day = 1 if said == "first" else 31 if said.startswith("last") else int(re.match(r"\d+", said).group())
        w = parse_when((rest[: e.start()] + " " + rest[e.end():]).strip(), now)
        if w.day or not 1 <= day <= 31:
            return None
        repeat, what = f"m{day}", w.rest
        due = first_due(repeat, w.at or clock(9), now)
    elif e := EVERY_YEAR.search(rest):
        left = (rest[: e.start()] + " " + rest[e.end():]).strip()
        w = parse_when(left, now)
        if not w.day or not (MONTH_DAY.search(left) or DAY_MONTH.search(left)):
            return "Which day of the year? Say it like \"remind me every year on june 5 to call grandma\"."
        repeat, what = f"y{w.day:%m%d}", w.rest
        due = first_due(repeat, w.at or clock(9), now)
    elif e := EVERY_DAY.search(rest):
        part = (e.group("part") or e.group("when") or "").lower()
        repeat = repeat_days(e.group("days") or ("daily" if e.group("daily") or part in _PART_AT else part))
        if not repeat:
            return None
        # the part of the day goes back in next to the time, where parse_when uses it: "every night at 10"
        left = (rest[: e.start()] + " " + rest[e.end():]).strip()
        w = parse_when(left, now)
        if w.day:
            return None             # "every day until friday"
        if part in _PART_AT and w.at and not re.search(r"\d\s*[ap]\.?m|\d\d:|noon|midnight", left, re.I):
            hour = w.at.hour % 12 + (0 if part == "morning" else 12)
            w.at = w.at.replace(hour=0 if part == "night" and hour == 12 and w.at.hour == 12 else hour)
        due, what = first_due(repeat, w.at or _PART_AT.get(part, clock(9)), now), w.rest
    else:
        return None
    what = re.sub(r"^\s*(?:to|that|about)\s+", "", re.sub(r"\s+", " ", what).strip(" ,.!"), flags=re.I)
    if not what:
        return "Remind you of what?"
    try:
        r = alerts.add(due, what, repeat=repeat)
    except ValueError as err:
        return str(err).capitalize() + "."
    from .tools import describe_due
    return f"{'Alarm' if r.text in ALARMS else 'Reminder'} set {say_repeat(repeat)}, next {describe_due(r.due, tz)}: {r.text}. Say \"cancel reminder {r.id}\" to stop it."


def _change(text: str, alerts: "Alerts", tz: str) -> str | None:
    """"Move my gym reminder to 7pm", "change my alarm to 6:30", "push reminder 2 to friday"."""
    m = CHANGE.match(text)
    if not m:
        return None
    mine = [r for r in alerts.reminders if r.kind == "reminder"]
    name = (m.group("name") or "").strip().lower()
    if m.group("id"):
        hits = [r for r in mine if r.id == int(m.group("id"))]
    elif m.group("alarm"):
        hits = [r for r in mine if r.text in ALARMS]
    else:
        hits = [r for r in mine if name in r.text.lower()]
    if len(hits) != 1:
        if not hits:
            return "There's no alarm set." if m.group("alarm") else f"There's no reminder {m.group('id') or 'about ' + name}."
        return "Which one? " + " ".join(f"Reminder {r.id} {describe(r, tz)}." for r in hits)
    r, zone = hits[0], ZoneInfo(tz)
    now, old = datetime.now(zone), datetime.fromtimestamp(hits[0].due, zone)
    said = m.group("when")
    bare = re.fullmatch(r"(?:at\s+)?(\d{1,2})(?::(\d\d))?", said, re.I)
    if bare and 1 <= int(bare.group(1)) <= 12:          # "to 7": whichever 7 is nearer the time it was
        base = int(bare.group(1)) % 12 * 60 + int(bare.group(2) or 0)
        was = old.hour * 60 + old.minute
        minutes = min((base, base + 720), key=lambda t: min(abs(t - was), 1440 - abs(t - was)))
        said = f"{minutes // 60:02d}:{minutes % 60:02d}"
    w = parse_when(said, now)
    if w.rest or (w.day is None and w.at is None) or w.at is None and w.part:
        return None
    at = w.at or old.time()
    if r.repeat:
        if w.day or r.repeat.startswith("s"):
            return "That one repeats, so I can only change its time. Cancel it and set a new one for other days."
        due = first_due(r.repeat, at, now)
    else:
        day = w.day or old.date()
        due = datetime.combine(day, at, zone).timestamp()
        if due <= now.timestamp() and w.day is None:
            due = datetime.combine(day + timedelta(days=1), at, zone).timestamp()
        if due <= now.timestamp():
            return "That time has already passed."
    alerts.move(r, due)
    return f"Moved: {'alarm' if r.text in ALARMS else 'reminder'} {describe(r, tz)}."


def _cancel_named(text: str, alerts: "Alerts") -> str | None:
    m = CANCEL_NAMED.match(text)
    if not m:
        return None
    name = m.group("name").lower()
    hits = [r for r in alerts.reminders if r.kind == "reminder" and name in r.text.lower()]
    if len(hits) != 1:
        return None if not hits else "Which one? " + " ".join(f"Reminder {r.id}: {r.text}." for r in hits)
    alerts.cancel(hits[0].id)
    return f"Cancelled reminder {hits[0].id}: {hits[0].text}."
