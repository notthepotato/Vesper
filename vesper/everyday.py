"""Small questions with exact answers: sums, percentages, "how many days until christmas", a coin, a die.

Small local models get these wrong with a straight face, so plain code answers them before any model is asked.
"""

from __future__ import annotations

import random
import re
from datetime import date, datetime

from .calc import CalcError, calculate
from .when import parse_when, say_day

_ASK = r"^\s*(?:(?:hey|ok|please)\s+)?"
MATH = re.compile(_ASK + r"(?:what(?:'s|\s+is)|how\s+much\s+is|calculate|compute|work\s+out)?\s*(?P<sum>.+?)[\s?.!=]*$", re.I)
PERCENT = re.compile(r"(\d+(?:\.\d+)?)\s*(?:%|percent)\s+of\s+(\d[\d,]*(?:\.\d+)?)", re.I)
_SAID = [(r"\bmultiplied\s+by\b|\btimes\b|(?<=\d)\s*[x×]\s*(?=\d)", "*"), (r"\bdivided\s+by\b|\bover\b|÷", "/"),
         (r"\bplus\b", "+"), (r"\bminus\b", "-"), (r"\bto\s+the\s+power\s+of\b", "**"), (r"\bsquared\b", "**2"),
         (r"(?<=\d),(?=\d{3}\b)", "")]
_SUM = re.compile(r"[\d\s.()+*/-]*\d[\d\s.()+*/-]*")
UNTIL = re.compile(_ASK + r"how\s+(?P<unit>many\s+days|long|many\s+weeks)\s+(?:(?:is\s+it|are\s+there|do\s+i\s+have)\s+)?(?:left\s+)?"
                   r"(?:until|till|til|to)\s+(?P<what>.+?)[\s?.!]*$", re.I)
WHAT_DAY = re.compile(_ASK + r"what\s+(?:day(?:\s+of\s+the\s+week)?|date)\s+(?:is|will)\s+(?:it\s+(?:be\s+)?)?(?P<when>.+?)(?:\s+(?:on|be))?[\s?.!]*$", re.I)
COIN = re.compile(_ASK + r"(?:flip|toss)\s+a\s+coin|" + _ASK + r"heads\s+or\s+tails[\s?.!]*$", re.I)
DICE = re.compile(_ASK + r"roll\s+(?:(?P<n>\d{1,2}|a|an|one|two|three|four|five|six)\s*)?"
                  r"(?:d(?P<sides>\d{1,4})|(?P<word>die|dice)|(?P<long>\d{1,4})[\s-]sided\s+(?:die|dice))[\s?.!]*$", re.I)
_COUNT = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6}
_HOLIDAYS = {"christmas eve": (12, 24), "christmas": (12, 25), "christmas day": (12, 25), "xmas": (12, 25), "halloween": (10, 31),
             "new year": (1, 1), "new years": (1, 1), "new year's": (1, 1), "new years day": (1, 1), "new year's day": (1, 1),
             "new year's eve": (12, 31), "new years eve": (12, 31), "valentine's day": (2, 14), "valentines day": (2, 14)}


def _day(text: str, now: datetime) -> date | None:
    name = re.sub(r"^the\s+", "", text.strip().lower())
    if name in _HOLIDAYS:
        d = date(now.year, *_HOLIDAYS[name])
        return d if d >= now.date() else d.replace(year=now.year + 1)
    w = parse_when(text, now)
    return w.day if w.day and not w.rest and not w.at else None


def _sum(text: str) -> str | None:
    m = MATH.match(text)
    if not m:
        return None
    s = PERCENT.sub(lambda p: f"({p.group(1)}/100*{p.group(2)})", m.group("sum"))
    for pattern, sign in _SAID:
        s = re.sub(pattern, sign, s, flags=re.I)
    # only a whole sum: "555-1234" and "12/25" on their own are a phone number and a date
    if not _SUM.fullmatch(s) or not re.search(r"[\d)]\s*[-+*/]", s) or re.fullmatch(r"[\d-]+|\d+/\d+(?:/\d+)?", s.strip()):
        return None
    try:
        answer = calculate(s)
    except CalcError as e:
        return f"That doesn't work out: {e}." if "zero" in str(e) else None
    return f"{answer.split(' = ')[-1]}."


def answer(text: str, now: datetime) -> str | None:
    if COIN.match(text):
        return random.choice(("Heads.", "Tails."))
    if m := DICE.match(text):
        n = _COUNT.get((m.group("n") or ("two" if (m.group("word") or "").lower() == "dice" else "a")).lower()) or int(m.group("n"))
        sides = int(m.group("sides") or m.group("long") or 6)
        if n < 1 or sides < 2:
            return None
        rolls = [random.randint(1, sides) for _ in range(n)]
        return f"{rolls[0]}." if n == 1 else f"{' and '.join(map(str, rolls)) if n == 2 else ', '.join(map(str, rolls))}: {sum(rolls)}."
    if m := UNTIL.match(text):
        d = _day(m.group("what"), now)
        if d is None:
            return None
        n = (d - now.date()).days
        if n < 1:
            return "That's today." if n == 0 else None
        weeks = "weeks" in m.group("unit").lower()
        count = f"{n // 7} week{'s' if n // 7 != 1 else ''}" + (f" and {n % 7} day{'s' if n % 7 != 1 else ''}" if n % 7 else "") \
            if weeks and n >= 7 else f"{n} day{'s' if n != 1 else ''}"
        return f"{count[:1].upper() + count[1:]}. It's {'tomorrow' if n == 1 else 'on ' + say_day(d, now.date())}."
    if m := WHAT_DAY.match(text):
        d = _day(m.group("when"), now)
        if d:
            return f"{d.strftime('%A, %B %-d')}" + (f", {d.year}." if d.year != now.year else ".")
        return None
    return _sum(text)
