"""Things VESPER tells you without being asked: reminders you set, and your 3D printers finishing or failing.

Each alert becomes an event the CYBERDECK page picks up (GET /events), and, if VESPER_NTFY_URL is set, a push
notification on your phone through ntfy (https://ntfy.sh, free; install the ntfy app and subscribe to the
same topic). Reminders are saved to disk, so they survive a restart.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import asdict, dataclass, replace
from typing import Any, Callable
from zoneinfo import ZoneInfo

import httpx

from . import store
from .agenda import Agenda
from .config import Settings
from .mesh import MeshHub
from .timers import next_due

log = logging.getLogger("vesper.alerts")

PRINTER_CHECK_S = 60.0
MAX_EVENTS = 50
MAX_REMINDERS = 50


@dataclass
class Reminder:
    id: int
    due: float  # unix time
    text: str
    kind: str = "reminder"  # or "timer"
    repeat: str = ""  # weekdays as digits ("01234") or "s7200": see timers.py


@dataclass
class Event:
    id: int
    t: float
    kind: str  # "reminder", "printer", "mesh" or "calendar"
    text: str


async def fetch_printer(client: httpx.AsyncClient, url: str, api_key: str = "") -> dict[str, Any]:
    """Moonraker's print_stats / display_status / temperatures for one printer."""
    headers = {"X-Api-Key": api_key} if api_key else {}
    r = await client.get(
        f"{url}/printer/objects/query?print_stats&virtual_sdcard&display_status&extruder&heater_bed",
        headers=headers,
    )
    r.raise_for_status()
    return r.json()["result"]["status"]


class Alerts:
    def __init__(self, settings: Settings, http_factory: Callable[[], httpx.AsyncClient] | None = None,
                 mesh: MeshHub | None = None, agenda: Agenda | None = None):
        self.agenda = agenda
        self.on_alert: Callable[[str, str], None] | None = None     # (kind, text): the voice says it
        self.s = settings
        self.mesh = mesh
        self.path = settings.data_dir / "reminders.json"
        self._http_factory = http_factory
        self.reminders: list[Reminder] = []
        self.last_fired: tuple[Reminder, float] | None = None       # for "snooze"
        self.asked_length = 0.0         # when "for how long?" was asked (monotonic)
        self.events: deque[Event] = deque(maxlen=MAX_EVENTS)
        self._next_event = 1
        self._printer_state: dict[str, tuple[str, str]] = {}  # name -> (state, filename)
        self._next_printer_check = 0.0
        self._wake = asyncio.Event()
        self.last_notify_error: str | None = None
        self._load()

    # ---- storage ---------------------------------------------------------------
    def _load(self) -> None:
        def read(rows: Any) -> list[Reminder]:
            if not isinstance(rows, list):
                raise ValueError("not a list")
            out = []
            for r in rows:
                try:
                    out.append(Reminder(int(r["id"]), float(r["due"]), str(r["text"]), str(r.get("kind", "reminder")), str(r.get("repeat", ""))))
                except (KeyError, TypeError, ValueError, AttributeError):
                    log.warning("skipping a reminder that can't be read")       # one bad row doesn't cost you the rest
            return sorted(out, key=lambda r: r.due)
        self.reminders = store.load(self.path, read) or []

    def _save(self) -> None:
        store.save(self.path, [asdict(r) for r in self.reminders])

    def _http(self) -> httpx.AsyncClient:
        return self._http_factory() if self._http_factory else httpx.AsyncClient(timeout=8.0)

    # ---- reminders ---------------------------------------------------------------
    def add(self, due: float, text: str, kind: str = "reminder", repeat: str = "") -> Reminder:
        text = text.strip().rstrip(".")
        if len(self.reminders) >= MAX_REMINDERS:
            raise ValueError(f"there are already {MAX_REMINDERS} reminders waiting")
        rid = max((r.id for r in self.reminders), default=0) + 1
        rem = Reminder(rid, due, text, kind, repeat)
        self.reminders.append(rem)
        self.reminders.sort(key=lambda r: r.due)
        self._save()
        self._wake.set()
        return rem

    def move(self, rem: Reminder, due: float) -> None:
        rem.due = due
        self.reminders.sort(key=lambda r: r.due)
        self._save()
        self._wake.set()

    def cancel(self, rid: int) -> Reminder | None:
        for r in self.reminders:
            if r.id == rid:
                self.reminders.remove(r)
                self._save()
                return r
        return None

    # ---- events ------------------------------------------------------------------
    def _event(self, kind: str, text: str) -> Event:
        ev = Event(self._next_event, time.time(), kind, text)
        self._next_event += 1
        self.events.append(ev)
        log.info("alert: %s", text)
        return ev

    def events_after(self, after: int) -> list[dict[str, Any]]:
        return [asdict(e) for e in self.events if e.id > after]

    @property
    def last_event_id(self) -> int:
        return self._next_event - 1

    async def notify(self, text: str, title: str, tags: str = "") -> None:
        if not self.s.ntfy_url:
            return
        headers = {"Title": title}
        if tags:
            headers["Tags"] = tags
        if self.s.ntfy_token:
            headers["Authorization"] = f"Bearer {self.s.ntfy_token}"
        try:
            async with self._http() as client:
                r = await client.post(self.s.ntfy_url, content=text.encode("utf-8"), headers=headers)
                r.raise_for_status()
            self.last_notify_error = None
        except httpx.HTTPError as e:
            self.last_notify_error = f"{type(e).__name__}"
            log.warning("ntfy push failed: %s", e)

    async def _alert(self, kind: str, text: str, title: str, tags: str) -> None:
        self._event(kind, text)
        if self.on_alert:
            self.on_alert(kind, text)
        await self.notify(text, title, tags)

    # ---- the loop ----------------------------------------------------------------
    async def fire_due(self, now: float | None = None) -> int:
        now = time.time() if now is None else now
        due = [r for r in self.reminders if r.due <= now]
        if not due:
            return 0
        self.reminders = [r for r in self.reminders if r.due > now]
        for r in due:
            if r.repeat:
                try:
                    again = next_due(r.due, r.repeat, now, ZoneInfo(self.s.timezone))
                except ValueError:
                    log.warning("reminder %s has a repeat I don't understand, dropping it", r.id)
                    continue
                self.reminders.append(replace(r, due=again))
        self.reminders.sort(key=lambda r: r.due)
        try:
            self._save()
        except OSError as e:            # a full disk mustn't keep them from ringing
            log.warning("couldn't save reminders: %s", e.strerror)
        for r in due:
            late = now - r.due
            suffix = f" (I was {round(late / 60)} min late, I was offline)" if late > 120 else ""
            self.last_fired = (r, now)
            if r.kind == "timer":
                name = r.text if r.text.endswith("timer") else f"{r.text} timer"
                await self._alert("reminder", f"Time's up: {name}{suffix}", f"{self.s.name} timer", "alarm_clock")
            else:
                await self._alert("reminder", f"Reminder: {r.text}{suffix}", f"{self.s.name} reminder", "alarm_clock")
        return len(due)

    async def check_printers(self) -> None:
        if not (self.s.printers and self.s.printer_alerts):
            return
        async with self._http() as client:
            for name, url in self.s.printers.items():
                try:
                    st = await fetch_printer(client, url, self.s.moonraker_api_key)
                except (httpx.HTTPError, KeyError, ValueError):
                    continue  # offline printers are normal (powered off); don't alert
                ps = st.get("print_stats", {})
                state, fname = ps.get("state", "unknown"), ps.get("filename") or ""
                before = self._printer_state.get(name)
                self._printer_state[name] = (state, fname)
                if not before or before[0] not in ("printing", "paused") or state == before[0]:
                    continue
                file_part = f" {before[1] or fname}" if (before[1] or fname) else ""
                if state == "complete":
                    await self._alert("printer", f"{name} finished printing{file_part}.", f"{name} done", "white_check_mark")
                elif state == "error":
                    msg = ps.get("message") or "no details"
                    await self._alert("printer", f"{name} stopped with an error: {msg}.", f"{name} error", "warning")
                elif state == "cancelled":
                    await self._alert("printer", f"{name}'s print{file_part} was cancelled.", f"{name} cancelled", "x")

    async def check_mesh(self) -> None:
        """New mesh messages, if you asked to be told about them (VESPER_MESH_ALERTS)."""
        if self.mesh is None:
            return
        for m in self.mesh.take_new():
            direct = m["to"] == self.mesh.me
            if self.s.mesh_alerts == "all" or (self.s.mesh_alerts == "dm" and direct):
                await self._alert("mesh", f"Mesh from {self.mesh.label(m['frm'])}: {m['text']}",
                                  "Mesh message", "satellite")

    async def check_calendar(self) -> None:
        if self.agenda is not None:
            for text in self.agenda.due():
                await self._alert("calendar", f"Coming up: {text}.", "Coming up", "calendar")

    async def _keep_calendars_fresh(self) -> None:
        """On its own, so a slow calendar server never holds up a reminder."""
        while self.agenda is not None:
            try:
                await self.agenda.refresh()
            except Exception:
                log.exception("calendar refresh failed")
            await asyncio.sleep(30)

    async def run(self) -> None:
        """Background loop: fire reminders on time and watch the printers. Runs until cancelled."""
        fresh = asyncio.create_task(self._keep_calendars_fresh())
        try:
            await self._loop()
        finally:
            fresh.cancel()

    async def _loop(self) -> None:
        while True:
            try:
                await self.fire_due()
                await self.check_mesh()
                await self.check_calendar()
                now = time.monotonic()
                if now >= self._next_printer_check:
                    self._next_printer_check = now + PRINTER_CHECK_S
                    await self.check_printers()
            except asyncio.CancelledError:
                raise
            except Exception:  # never let one bad cycle stop the alerts
                log.exception("alerts loop error")
            wait = 5.0
            if self.reminders:
                wait = max(0.2, min(wait, self.reminders[0].due - time.time()))
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass

    def status(self) -> dict[str, Any]:
        return {
            "reminders": len(self.reminders),
            "next_reminder": asdict(self.reminders[0]) if self.reminders else None,
            "snooze": True,
            "push": bool(self.s.ntfy_url),
            "push_error": self.last_notify_error,
            "last_event_id": self.last_event_id,
        }
