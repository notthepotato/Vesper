"""Vesper's tools. Each one is a plain async function Claude can call.

To add a tool: write a function with the @tool decorator, add it to the list
returned by build_tools(), and it's automatically allowed (see brain.py).
"""

from __future__ import annotations

from typing import Any, Callable

import httpx
from claude_agent_sdk import SdkMcpTool, tool

from .config import Settings
from .memory import MemoryStore

HTTP_TIMEOUT = 8.0

# WMO weather codes used by Open-Meteo.
WMO = {
    0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast",
    45: "foggy", 48: "freezing fog",
    51: "light drizzle", 53: "drizzle", 55: "heavy drizzle",
    56: "freezing drizzle", 57: "heavy freezing drizzle",
    61: "light rain", 63: "rain", 65: "heavy rain",
    66: "freezing rain", 67: "heavy freezing rain",
    71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains",
    80: "light showers", 81: "showers", 82: "violent showers",
    85: "snow showers", 86: "heavy snow showers",
    95: "thunderstorms", 96: "thunderstorms with hail", 99: "severe thunderstorms with hail",
}


def text(msg: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": msg}]}


def error(msg: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": msg}], "is_error": True}


def _optional_string(name: str, description: str) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {name: {"type": "string", "description": description}},
        "required": [],
    }


def _fmt_duration(seconds: float) -> str:
    seconds = int(max(seconds, 0))
    h, rem = divmod(seconds, 3600)
    m = rem // 60
    if h and m:
        return f"{h} h {m} min"
    if h:
        return f"{h} h"
    return f"{m} min"


def build_tools(
    settings: Settings,
    memory: MemoryStore,
    client_factory: Callable[[], httpx.AsyncClient] | None = None,
) -> list[SdkMcpTool]:
    """Create the tool list. client_factory exists so tests can fake the network."""

    def http() -> httpx.AsyncClient:
        if client_factory:
            return client_factory()
        return httpx.AsyncClient(timeout=HTTP_TIMEOUT)

    # ---------------------------------------------------------------- memory

    @tool(
        "remember",
        "Save a fact or preference to long-term memory. Use when the user asks you "
        "to remember something, or states a lasting preference about themselves.",
        {"text": str},
    )
    async def remember(args: dict[str, Any]) -> dict[str, Any]:
        note_text = (args.get("text") or "").strip()
        if not note_text:
            return error("Nothing to remember.")
        note = memory.add(note_text)
        return text(f"Saved as note {note.id}.")

    @tool(
        "forget",
        "Delete a saved note by its number (the notes and their numbers are in your system prompt).",
        {"note_id": int},
    )
    async def forget(args: dict[str, Any]) -> dict[str, Any]:
        removed = memory.remove(int(args["note_id"]))
        if not removed:
            return error(f"There's no note {args['note_id']}.")
        return text(f"Deleted note {removed.id}: {removed.text}")

    # --------------------------------------------------------------- weather

    metric = settings.units == "metric"
    temp_unit = "°C" if metric else "°F"
    wind_unit = "km/h" if metric else "mph"

    @tool(
        "weather",
        "Current weather and a 3-day forecast. Leave place empty for the user's home.",
        _optional_string("place", "City or place name. Empty means home."),
    )
    async def weather(args: dict[str, Any]) -> dict[str, Any]:
        try:
            return await _weather(args)
        except (httpx.HTTPError, KeyError, ValueError) as e:
            return error(f"The weather service didn't answer ({type(e).__name__}).")

    async def _weather(args: dict[str, Any]) -> dict[str, Any]:
        place = (args.get("place") or "").strip()
        async with http() as client:
            if place:
                r = await client.get(
                    "https://geocoding-api.open-meteo.com/v1/search",
                    params={"name": place, "count": 1, "language": "en", "format": "json"},
                )
                r.raise_for_status()
                results = r.json().get("results") or []
                if not results:
                    return error(f"Couldn't find a place called {place}.")
                hit = results[0]
                lat, lon = hit["latitude"], hit["longitude"]
                label = ", ".join(x for x in [hit.get("name"), hit.get("admin1")] if x)
            else:
                if settings.home_lat is None or settings.home_lon is None:
                    return error("Home location isn't set. Set VESPER_HOME_LAT and VESPER_HOME_LON in .env.")
                lat, lon, label = settings.home_lat, settings.home_lon, settings.home_label

            r = await client.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": lat,
                    "longitude": lon,
                    "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m",
                    "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                    "temperature_unit": "celsius" if metric else "fahrenheit",
                    "wind_speed_unit": "kmh" if metric else "mph",
                    "timezone": "auto",
                    "forecast_days": 3,
                },
            )
            r.raise_for_status()
            data = r.json()

        cur = data["current"]
        lines = [
            f"{label} now: {WMO.get(cur['weather_code'], 'unknown conditions')}, "
            f"{round(cur['temperature_2m'])}{temp_unit} (feels like {round(cur['apparent_temperature'])}{temp_unit}), "
            f"wind {round(cur['wind_speed_10m'])} {wind_unit}."
        ]
        daily = data["daily"]
        for i, day in enumerate(daily["time"]):
            rain = daily["precipitation_probability_max"][i]
            lines.append(
                f"{day}: {WMO.get(daily['weather_code'][i], 'unknown')}, "
                f"high {round(daily['temperature_2m_max'][i])}{temp_unit}, "
                f"low {round(daily['temperature_2m_min'][i])}{temp_unit}"
                + (f", {rain}% chance of rain" if rain is not None else "")
                + "."
            )
        return text("\n".join(lines))

    # ------------------------------------------------------- 3D printers

    printer_names = ", ".join(settings.printers) or "none configured"

    @tool(
        "printer_status",
        f"Status of the user's Klipper 3D printers via Moonraker: state, file, progress, "
        f"time left, temperatures. Printers: {printer_names}. Leave printer empty for all.",
        _optional_string("printer", "Printer name. Empty means all printers."),
    )
    async def printer_status(args: dict[str, Any]) -> dict[str, Any]:
        if not settings.printers:
            return error("No printers are set up. Add them to VESPER_PRINTERS in .env.")
        wanted = (args.get("printer") or "").strip().lower()
        if wanted:
            matches = {n: u for n, u in settings.printers.items() if wanted in n or n in wanted}
            if not matches:
                return error(f"I don't know a printer called {wanted}. I know: {printer_names}.")
        else:
            matches = settings.printers

        headers = {"X-Api-Key": settings.moonraker_api_key} if settings.moonraker_api_key else {}
        reports = []
        async with http() as client:
            for name, url in matches.items():
                try:
                    r = await client.get(
                        f"{url}/printer/objects/query?print_stats&virtual_sdcard&display_status&extruder&heater_bed",
                        headers=headers,
                    )
                    r.raise_for_status()
                    status = r.json()["result"]["status"]
                except (httpx.HTTPError, KeyError, ValueError) as e:
                    reports.append(f"{name}: unreachable ({type(e).__name__}).")
                    continue
                reports.append(_describe_printer(name, status))
        return text("\n".join(reports))

    tools = [remember, forget, weather, printer_status]
    return tools


def _describe_printer(name: str, status: dict[str, Any]) -> str:
    ps = status.get("print_stats", {})
    state = ps.get("state", "unknown")
    parts = [f"{name}: {state}"]

    if state in {"printing", "paused"}:
        progress = status.get("display_status", {}).get("progress") or status.get("virtual_sdcard", {}).get("progress") or 0.0
        if ps.get("filename"):
            parts.append(f"file {ps['filename']}")
        parts.append(f"{round(progress * 100)}% done")
        elapsed = ps.get("print_duration") or 0.0
        if progress > 0.02 and elapsed > 0:
            parts.append(f"roughly {_fmt_duration(elapsed / progress - elapsed)} left (estimate)")
    elif state in {"complete", "cancelled"} and ps.get("filename"):
        parts.append(f"last file {ps['filename']}")
    if state == "error" and ps.get("message"):
        parts.append(f"error: {ps['message']}")

    temps = []
    for key, label in (("extruder", "hotend"), ("heater_bed", "bed")):
        h = status.get(key)
        if h and h.get("temperature") is not None:
            t = f"{label} {round(h['temperature'])}°C"
            if h.get("target"):
                t += f" (target {round(h['target'])})"
            temps.append(t)
    if temps:
        parts.append(", ".join(temps))
    return "; ".join(parts) + "."
