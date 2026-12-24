"""\"Good morning\": the day in a few sentences. Weather, calendar, reminders, printers and mesh messages, put
together by plain code, so it's quick and doesn't touch a model or your Claude plan."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

import httpx

from .agenda import Agenda
from .alerts import Alerts, fetch_printer
from .config import Settings
from .lists import Lists
from .mesh import MeshHub
from .when import say_time

MORNING = re.compile(
    r"^\s*(?:good\s+morning(?:[\s,]+\w+)?|(?:give\s+me\s+)?(?:my|the|a)?\s*(?:(?:morning|daily)\s+)?(?:briefing|brief)|brief\s+me|"
    r"how(?:'s|\s+is)\s+my\s+day\s+looking)[\s.!?]*$", re.I)
WAIT_S = 6.0        # a slow service gets left out rather than holding up the rest


async def _weather(s: Settings, http: Callable[[], httpx.AsyncClient]) -> str:
    from .tools import WMO
    if s.home_lat is None or s.home_lon is None:
        return ""
    metric = s.units == "metric"
    async with http() as client:
        r = await client.get("https://api.open-meteo.com/v1/forecast", params={
            "latitude": s.home_lat, "longitude": s.home_lon, "current": "temperature_2m,weather_code",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
            "temperature_unit": "celsius" if metric else "fahrenheit", "timezone": "auto", "forecast_days": 1})
        r.raise_for_status()
    now, day = r.json()["current"], r.json()["daily"]
    rain = day["precipitation_probability_max"][0]
    return (f"It's {round(now['temperature_2m'])}° and {WMO.get(now['weather_code'], 'unknown')} now, "
            f"with a high of {round(day['temperature_2m_max'][0])}° and a low of {round(day['temperature_2m_min'][0])}°"
            + (f", and a {rain}% chance of rain" if rain and rain >= 20 else "") + ".")


async def _printers(s: Settings, http: Callable[[], httpx.AsyncClient]) -> str:
    async def one(client: httpx.AsyncClient, name: str, url: str) -> str:
        try:
            st = await fetch_printer(client, url, s.moonraker_api_key)
        except (httpx.HTTPError, KeyError, ValueError):
            return ""               # switched off, most likely
        state = st.get("print_stats", {}).get("state")
        done = round(100 * float((st.get("display_status") or st.get("virtual_sdcard") or {}).get("progress") or 0))
        return {"printing": f"{name} is {done}% through a print.", "paused": f"{name} is paused at {done}%.",
                "error": f"{name} stopped with an error."}.get(state, "")

    if not s.printers:
        return ""
    async with http() as client:
        return " ".join(filter(None, await asyncio.gather(*(one(client, n, u) for n, u in s.printers.items()))))


async def _try(job: Any) -> str:
    try:
        return await asyncio.wait_for(job, WAIT_S)
    except (httpx.HTTPError, asyncio.TimeoutError, KeyError, ValueError, IndexError, TypeError):
        return ""


async def briefing(s: Settings, alerts: Alerts, agenda: Agenda, mesh: MeshHub, http: Callable[[], httpx.AsyncClient],
                   lists: Lists | None = None) -> str:
    tz = ZoneInfo(s.timezone)
    now = datetime.now(tz)
    hello = "Good morning" if now.hour < 12 else "Good afternoon" if now.hour < 18 else "Good evening"
    weather, printers = await asyncio.gather(_try(_weather(s, http)), _try(_printers(s, http)))
    today = now.date()
    parts = [f"{hello}. It's {now.strftime('%A, %B %-d')}.", weather,
             agenda.say(today, today + timedelta(days=1), "today")]
    due = [(datetime.fromtimestamp(r.due, tz), r) for r in alerts.reminders if r.kind == "reminder"]
    due = [(at, r) for at, r in due if at.date() == today]
    if due:
        parts.append(f"Reminder{'s' if len(due) > 1 else ''}: " + "; ".join(f"{r.text}, {say_time(at)}" for at, r in due[:5]) + ".")
    todo = len(lists.lists.get("to-do", [])) if lists else 0
    if todo:
        parts.append(f"{todo} thing{'s' if todo != 1 else ''} on your to-do list.")
    parts.append(printers)
    unread = len(mesh.unread()) if mesh.have_snapshot else 0
    if unread:
        parts.append(f"{unread} new mesh message{'s' if unread != 1 else ''}.")
    return " ".join(p for p in parts if p)
