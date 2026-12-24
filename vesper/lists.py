"""Shopping, to-do and any other list, kept by plain code: "add milk and eggs to my shopping list",
"what's on my to-do list", "take the milk off my shopping list".
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path

log = logging.getLogger("vesper.lists")

MAX_ITEMS = 200
MAX_LISTS = 30
MAX_CHARS = 200
SAY_LIMIT = 25

_PLEASE = r"^\s*(?:(?:please|can\s+you|could\s+you)\s+)?"
# "my list", "the shopping list", "my to-do list", "my hardware store list"; also "my groceries"
_LIST = r"(?:(?:my|the|our|a)\s+)?(?:(?P<name>(?!list\b)[\w'-]+(?:\s+[\w'-]+){0,2}?)\s+)?list"
ADD = re.compile(_PLEASE + rf"(?:add|put|write|stick)\s+(?P<items>.+?)\s+(?:to|on|onto|in|down\s+on)\s+{_LIST}[\s.!]*$", re.I | re.S)
READ = re.compile(
    rf"^\s*(?:(?:what(?:'s|\s+is|\s+do\s+i\s+have)|is\s+there\s+anything|anything)\s+(?:left\s+)?on\s+{_LIST}|"
    rf"(?:read|show|check|tell)\s+(?:me\s+)?(?:what's\s+on\s+)?{_LIST.replace('?P<name>', '?P<name2>')}|"
    r"what\s+do\s+(?:i|we)\s+(?P<buy>need\s+(?:to\s+(?:buy|get)|from\s+the\s+(?:store|shop)))|what\s+do\s+i\s+(?P<do>(?:have|need)\s+to\s+do))(?:\s+(?:for\s+)?today)?[\s?.!]*$", re.I)
REMOVE = re.compile(
    _PLEASE + rf"(?:remove|delete|take|cross|check|tick|scratch|strike)\s+(?:off\s+)?(?P<items>.+?)\s+(?:off(?:\s+of)?|from|on)\s+{_LIST}[\s.!]*$", re.I | re.S)
CLEAR = re.compile(_PLEASE + rf"(?:clear|empty|erase|delete|wipe)\s+(?:everything\s+(?:on|from|off)\s+)?{_LIST}[\s.!]*$", re.I)
WHICH = re.compile(r"^\s*(?:what|which)\s+lists\s+(?:do\s+i\s+have|are\s+there)[\s?.!]*$|^\s*(?:show|list)\s+(?:me\s+)?my\s+lists[\s.!]*$", re.I)
_SHOPPING = {"shopping", "grocery", "groceries", "store", "supermarket", "food"}
_TODO = {"to-do", "todo", "to do", "task", "tasks", "chore", "chores"}
_PAIRS = re.compile(r"\b(mac(?:aroni)?|salt|half|peanut butter|oil|bread|fish|cookies|m)\s+and\s+(cheese|pepper|half|jelly|vinegar|butter|chips|cream|ms?)\b", re.I)


class ListError(ValueError):
    pass


def list_name(said: str | None) -> str | None:
    name = re.sub(r"\s+", " ", (said or "").strip().lower())
    return "shopping" if name in _SHOPPING else "to-do" if name in _TODO else name or None


def split_items(text: str, name: str) -> list[str]:
    """'milk, eggs and bread' -> three things. A to-do like 'call mom and dad' stays whole."""
    text = _PAIRS.sub(lambda m: f"{m.group(1)}\0{m.group(2)}", text.strip(" .!,"))
    if name == "to-do":
        parts = [text]
    else:
        parts = re.split(r"\s*,\s*(?:and\s+)?|\s+and\s+", text)
    out = []
    for p in parts:
        p = re.sub(r"\s+", " ", re.sub(r"^(?:some|the|a|an)\s+", "", p.replace("\0", " and ").strip(), flags=re.I))[:MAX_CHARS]
        if p:
            out.append(p)
    return out


def _join(items: list[str]) -> str:
    return "".join(items) if len(items) < 2 else ", ".join(items[:-1]) + " and " + items[-1]


def _was(items: list[str]) -> str:
    """"Milk was", "eggs were", "milk and tea were"."""
    return "was" if len(items) == 1 and not re.search(r"[^s]s$", items[0], re.I) else "were"


class Lists:
    def __init__(self, path: Path):
        self.path = path
        self.lists: dict[str, list[str]] = {}
        self.last = "shopping"          # what "the list" means
        try:
            data = json.loads(path.read_text())["lists"]
            self.lists = {str(k): [str(i) for i in v] for k, v in data.items() if isinstance(v, list)}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            log.warning("lists.json can't be read; keeping it aside")
            try:
                path.replace(path.with_suffix(f".broken-{int(time.time())}.json"))
            except OSError:
                pass

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"lists": self.lists}, indent=1, ensure_ascii=False))
        tmp.replace(self.path)

    def _pick(self, said: str | None) -> str:
        """The list meant. With no name: the last one used."""
        self.last = list_name(said) or self.last
        return self.last

    def add(self, items: list[str], said: str | None) -> str:
        name = list_name(said) or self.last
        have = self.lists.get(name, [])
        if name not in self.lists and len(self.lists) >= MAX_LISTS:
            raise ListError(f"There are already {MAX_LISTS} lists. Clear one first.")
        new = []
        for i in items:
            if i.lower() not in {x.lower() for x in have + new}:
                new.append(i)
        if len(have) + len(new) > MAX_ITEMS:
            raise ListError(f"The {name} list is full.")
        self.last = name
        if not new:
            return f"{_join(items)[:1].upper() + _join(items)[1:]} {'is' if _was(items) == 'was' else 'are'} already on the {name} list."
        self.lists[name] = have + new
        self._save()
        old = [i for i in items if i not in new]
        already = f" {_join(old)[:1].upper() + _join(old)[1:]} {_was(old)} already there." if old else ""
        return f"Added {_join(new)} to the {name} list.{already}"

    def read(self, said: str | None) -> str:
        name = self._pick(said)
        items = self.lists.get(name, [])
        if not items:
            return f"Nothing on the {name} list."
        more = f", and {len(items) - SAY_LIMIT} more" if len(items) > SAY_LIMIT else ""
        shown = items[:SAY_LIMIT]
        return f"On the {name} list: {', '.join(shown) + more if more else _join(shown)}."

    def remove(self, items: list[str], said: str | None) -> str:
        name = self._pick(said)
        have = self.lists.get(name, [])
        gone, missing = [], []
        for want in items:
            w = want.lower()
            hits = [x for x in have if x.lower() == w] or [x for x in have if re.search(rf"\b{re.escape(w)}", x, re.I)]
            if len(hits) > 1:
                raise ListError(f"Which one? {_join(hits)}.")
            if hits:
                have = [x for x in have if x != hits[0]]
                gone.append(hits[0])
            else:
                missing.append(want)
        if gone:
            self.lists[name] = have
            self._save()
        lost = f"{_join(missing)[:1].upper() + _join(missing)[1:]} {_was(missing)}n't on the {name} list."
        if not gone:
            return lost
        left = f"{len(have)} left." if have else "That was the last one."
        return f"Took {_join(gone)} off the {name} list. " + (lost if missing else left)

    def clear(self, name: str) -> str:
        n = len(self.lists.pop(name, []))
        self._save()
        return f"Cleared the {name} list, {n} thing{'s' if n != 1 else ''}."

    def wants_clear(self, text: str) -> str | None:
        """The list that "clear my shopping list" is about. The router asks before anything goes."""
        m = CLEAR.match(text)
        return self._pick(m.group("name")) if m else None

    def answer(self, text: str) -> str | None:
        try:
            if WHICH.match(text):
                names = [f"{n} ({len(i)})" for n, i in self.lists.items() if i]
                return f"Your lists: {_join(names)}." if names else "No lists yet. Say \"add milk to my shopping list\" to start one."
            if m := ADD.match(text):
                name = list_name(m.group("name")) or self.last
                items = split_items(m.group("items"), name)
                return self.add(items, name) if items else None
            if m := READ.match(text):
                return self.read("shopping" if m.group("buy") else "to-do" if m.group("do") else m.group("name") or m.group("name2"))
            if m := REMOVE.match(text):
                name = list_name(m.group("name")) or self.last
                return self.remove(split_items(m.group("items"), name), name)
        except ListError as e:
            return str(e)
        return None
