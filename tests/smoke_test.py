"""Offline smoke test: checks tools, brain wiring and the HTTP API without calling Claude or the internet.

    .venv/bin/python tests/smoke_test.py
"""

import asyncio
import os
import sys
import tempfile
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

TMP = Path(tempfile.mkdtemp())
os.environ.update(
    {
        "VESPER_TOKEN": "t" * 40,
        "VESPER_DATA_DIR": str(TMP),
        "VESPER_PRINTERS": "trident=http://trident.test:7125,delta=http://delta.test:7125",
        "VESPER_HOME_LAT": "36.17",
        "VESPER_HOME_LON": "-115.14",
        "VESPER_HOME_LABEL": "Las Vegas",
        "CLAUDE_CODE_OAUTH_TOKEN": "fake",
    }
)

from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock  # noqa: E402

import vesper.brain as brain_mod  # noqa: E402
from vesper.config import Settings  # noqa: E402
from vesper.memory import MemoryStore  # noqa: E402
from vesper.server import create_app  # noqa: E402
from vesper.tools import build_tools  # noqa: E402

PASS = 0


def check(cond, label):
    global PASS
    if not cond:
        raise AssertionError(label)
    PASS += 1
    print(f"  ok  {label}")


# ---------------------------------------------------------------- fake network

PRINTER_POSTS = []


def fake_network(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if "geocoding-api.open-meteo.com" in url:
        if "Nowhere" in url:
            return httpx.Response(200, json={})
        return httpx.Response(200, json={"results": [{"name": "Tokyo", "admin1": "Tokyo", "country": "Japan",
                                                      "latitude": 35.7, "longitude": 139.7, "timezone": "Asia/Tokyo"}]})
    if "en.wikipedia.org/w/api.php" in url:
        if "Zzyzxq" in url:
            return httpx.Response(200, json={"query": {"search": []}})
        assert request.headers.get("user-agent", "").startswith("VESPER/"), "Wikipedia wants a User-Agent"
        return httpx.Response(200, json={"query": {"search": [{"title": "Ohm's law"}]}})
    if "en.wikipedia.org/api/rest_v1/page/summary/Ohm's_law" in url:
        return httpx.Response(200, json={"title": "Ohm's law", "extract": "Ohm's law states that the current through a "
                                         "conductor between two points is directly proportional to the voltage. " * 20})
    if request.method == "POST" and "/printer/print/" in url and "delta.test" not in url:
        PRINTER_POSTS.append(url)
        return httpx.Response(200, json={"result": "ok"})
    if "api.open-meteo.com" in url:
        return httpx.Response(200, json={
            "current": {"temperature_2m": 71.6, "apparent_temperature": 70.2, "weather_code": 2, "wind_speed_10m": 8.4},
            "daily": {
                "time": ["2026-12-08", "2026-12-09", "2026-12-10"],
                "weather_code": [2, 61, 0],
                "temperature_2m_max": [74, 66, 70],
                "temperature_2m_min": [50, 48, 47],
                "precipitation_probability_max": [5, 60, None],
            },
        })
    if "trident.test" in url:
        assert "print_stats" in url and "heater_bed" in url
        return httpx.Response(200, json={"result": {"status": {
            "print_stats": {"state": "printing", "filename": "benchy.gcode", "print_duration": 1800.0},
            "display_status": {"progress": 0.4},
            "virtual_sdcard": {"progress": 0.39},
            "extruder": {"temperature": 249.6, "target": 250.0},
            "heater_bed": {"temperature": 99.8, "target": 100.0},
        }}})
    if "delta.test" in url:
        raise httpx.ConnectError("no route", request=request)
    return httpx.Response(404)


def client_factory():
    return httpx.AsyncClient(transport=httpx.MockTransport(fake_network))


async def test_tools(settings):
    print("tools")
    mem = MemoryStore(TMP / "mem-test.json")
    tools = {t.name: t.handler for t in build_tools(settings, mem, client_factory)}
    check(set(tools) == BASE_TOOLS, "nine tools registered (no reminder tools without alerts)")

    r = await tools["remember"]({"text": "Trident has the 0.6 nozzle"})
    check("note 1" in r["content"][0]["text"], "remember saves note 1")
    check("Trident has the 0.6 nozzle" in mem.as_prompt_block(), "note shows in prompt block")
    check(MemoryStore(TMP / "mem-test.json").notes[0].text == "Trident has the 0.6 nozzle", "note persists to disk")
    for i in range(5):
        mem.notes.append(type(mem.notes[0])(i + 2, "x" * 100, 0.0))
    block = mem.as_prompt_block(250)
    check(block.startswith("(4 older notes not shown)") and "[note 6]" in block and len(block) < 300, "long note lists are cut, newest kept")
    del mem.notes[1:]
    r = await tools["forget"]({"note_id": 1})
    check("Deleted note 1" in r["content"][0]["text"] and not mem.notes, "forget deletes it")
    r = await tools["forget"]({"note_id": 99})
    check(r.get("is_error"), "forget unknown note is an error")

    r = await tools["weather"]({})
    t = r["content"][0]["text"]
    check(t.startswith("Las Vegas now: partly cloudy, 72°F") and "60% chance of rain" in t, "home weather")
    r = await tools["weather"]({"place": "Tokyo"})
    check(r["content"][0]["text"].startswith("Tokyo, Tokyo now"), "weather by place name")
    r = await tools["weather"]({"place": "Nowhere"})
    check(r.get("is_error"), "unknown place is an error")

    r = await tools["printer_status"]({})
    t = r["content"][0]["text"]
    print("     ", t.replace("\n", "\n      "))
    check("trident: printing; file benchy.gcode; 40% done; roughly 45 min left" in t, "trident progress + ETA")
    check("hotend 250°C (target 250), bed 100°C (target 100)" in t, "temperatures")
    check("delta: unreachable (ConnectError)" in t, "offline printer handled")
    r = await tools["printer_status"]({"printer": "trident"})
    check("delta" not in r["content"][0]["text"], "single printer filter")
    r = await tools["printer_status"]({"printer": "prusa"})
    check(r.get("is_error"), "unknown printer is an error")

    r = await tools["printer_action"]({"printer": "trident", "action": "pause"})
    check(r["content"][0]["text"] == "trident: print paused." and PRINTER_POSTS[-1].endswith("/printer/print/pause"),
          "pause a print")
    r = await tools["printer_action"]({"printer": "trident", "action": "cancel"})
    check(r.get("is_error") and PRINTER_POSTS[-1].endswith("/pause"), "the model can't cancel a print")
    r = await tools["printer_action"]({"action": "resume"})
    check(r.get("is_error") and "Which printer" in r["content"][0]["text"], "two printers: asks which")
    r = await tools["printer_action"]({"printer": "delta", "action": "resume"})
    check(r.get("is_error") and "unreachable" in r["content"][0]["text"], "offline printer can't resume")

    r = await tools["calculate"]({"expression": "par(4.7k, 10k)"})
    check(r["content"][0]["text"] == "par(4.7k, 10k) = 3197.278912 (3.197k)", "calculator: parallel resistors")
    r = await tools["calculate"]({"expression": "__import__('os').system('id')"})
    check(r.get("is_error"), "calculator refuses code")

    r = await tools["world_time"]({"place": "Tokyo"})
    t = r["content"][0]["text"]
    check(t.startswith("In Tokyo, Japan it's ") and "(JST)" in t and "ahead of you" in t, "world time by place")
    r = await tools["world_time"]({"place": "America/Los_Angeles"})
    check("same time as you" in r["content"][0]["text"], "world time by zone name")
    r = await tools["world_time"]({"place": "Nowhere"})
    check(r.get("is_error"), "world time: unknown place")

    r = await tools["wiki_lookup"]({"topic": "ohms law"})
    t = r["content"][0]["text"]
    check(t.startswith("Ohm's law (Wikipedia): Ohm's law states") and len(t) < 1000 and t.endswith("."),
          "Wikipedia summary, trimmed at a sentence")
    r = await tools["wiki_lookup"]({"topic": "Zzyzxq"})
    check(r.get("is_error"), "Wikipedia: nothing found")

    r = await tools["deck_status"]({})
    t = r["content"][0]["text"]
    check(t.startswith("Deck: ") and "memory" in t and "disk" in t, "deck status")


async def test_alerts(settings):
    print("alerts")
    import time as _t

    from vesper.alerts import Alerts
    from vesper.tools import parse_clock
    from datetime import datetime
    from zoneinfo import ZoneInfo

    pushes = []

    def push_network(request: httpx.Request) -> httpx.Response:
        if "ntfy.test" in str(request.url):
            pushes.append((request.headers.get("title"), request.content.decode()))
            return httpx.Response(200)
        return fake_network(request)

    settings.ntfy_url = "https://ntfy.test/vesper-x"
    al = Alerts(settings, lambda: httpx.AsyncClient(transport=httpx.MockTransport(push_network)))
    mem = MemoryStore(TMP / "mem-alerts.json")
    tools = {t.name: t.handler for t in build_tools(settings, mem, client_factory, alerts=al)}
    check(set(tools) == BASE_TOOLS | {"set_reminder", "list_reminders", "cancel_reminder"}, "reminder tools with alerts")

    r = await tools["set_reminder"]({"text": "check the print", "in_minutes": 20})
    check(r["content"][0]["text"].startswith("Reminder 1 set in 20 min ("), "reminder in 20 minutes")
    r = await tools["set_reminder"]({"text": "call mom", "at": "5:30pm"})
    check("Reminder 2 set" in r["content"][0]["text"], "reminder at a clock time")
    r = await tools["set_reminder"]({"text": "x", "at": "25:99"})
    check(r.get("is_error"), "bad clock time is refused")
    r = await tools["set_reminder"]({"text": "x"})
    check(r.get("is_error"), "a reminder needs a time")
    check(len(Alerts(settings).reminders) == 2, "reminders are saved to disk")
    r = await tools["list_reminders"]({})
    check("Reminder 1" in r["content"][0]["text"] and "call mom" in r["content"][0]["text"], "list reminders")
    r = await tools["cancel_reminder"]({"reminder_id": 2})
    check(r["content"][0]["text"] == "Cancelled reminder 2: call mom." and len(al.reminders) == 1, "cancel a reminder")

    now = datetime(2026, 12, 23, 18, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
    check(parse_clock("5pm", now).day == 24 and parse_clock("19:15", now).hour == 19, "clock times roll to the next one")

    noon2 = datetime(2026, 12, 23, 14, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
    check(parse_clock("5", noon2).hour == 17 and parse_clock("1:30", noon2).hour == 1 and parse_clock("05:00", noon2).hour == 5,
          "'at 5' in the afternoon means 5 PM")

    al.reminders[0].due = _t.time() - 1
    fired = await al.fire_due()
    ev = al.events_after(0)
    check(fired == 1 and ev[-1]["kind"] == "reminder" and ev[-1]["text"] == "Reminder: check the print", "reminder fires")
    check(pushes[-1] == ("Vesper reminder", "Reminder: check the print"), "and is pushed to the phone")
    check(not al.reminders and not Alerts(settings).reminders, "a fired reminder is gone, also on disk")

    states = iter(["printing", "printing", "complete"])

    def printer_network(request: httpx.Request) -> httpx.Response:
        if "trident.test" in str(request.url):
            return httpx.Response(200, json={"result": {"status": {"print_stats": {
                "state": next(states), "filename": "benchy.gcode"}}}})
        return push_network(request)

    al2 = Alerts(settings, lambda: httpx.AsyncClient(transport=httpx.MockTransport(printer_network)))
    for _ in range(3):
        await al2.check_printers()
    ev = al2.events_after(0)
    check(len(ev) == 1 and ev[0]["text"] == "trident finished printing benchy.gcode.", "print finished alert, once")
    check(pushes[-1] == ("trident done", "trident finished printing benchy.gcode."), "print finished push")
    check(al2.events_after(ev[0]["id"]) == [], "events_after skips what the deck already has")
    settings.ntfy_url = ""


BASE_TOOLS = {"remember", "forget", "weather", "printer_status", "printer_action", "calculate", "deck_status",
              "world_time", "wiki_lookup"}


# ----------------------------------------------------------- fake Claude

CALLS = []


async def fake_query(prompt, options):
    CALLS.append((prompt, options))
    n = len(CALLS)
    yield AssistantMessage(content=[TextBlock(text=f"Reply {n}, sir.")], model="haiku")
    yield ResultMessage(
        subtype="success", duration_ms=900, duration_api_ms=800, is_error=False,
        num_turns=1, session_id=f"session-{n}", total_cost_usd=0.0012, result=f"Reply {n}, sir.",
    )


async def test_brain(settings):
    print("brain")
    brain_mod.query = fake_query
    b = brain_mod.Brain(settings)
    r1 = await b.ask("hello")
    prompt, opts = CALLS[-1]
    check(r1.reply == "Reply 1, sir." and r1.new_conversation, "first ask starts a conversation")
    check(prompt.startswith("[") and "] hello" in prompt, "time is stamped onto the prompt")
    check(opts.tools == ["WebSearch"], "only WebSearch built-in is available")
    check(opts.permission_mode == "dontAsk" and opts.setting_sources == [] and opts.strict_mcp_config, "locked-down options")
    check(set(opts.allowed_tools) == {"WebSearch"} | {f"mcp__vesper__{t}" for t in BASE_TOOLS}, "allowed tools list")
    check("trident, delta" in opts.system_prompt and "Vesper" in opts.system_prompt, "system prompt has abilities")
    check(opts.resume is None, "no resume on first ask")

    r2 = await b.ask("and tomorrow?")
    check(CALLS[-1][1].resume == "session-1" and not r2.new_conversation, "follow-up resumes the session")
    r3 = await b.ask("new topic", new_conversation=True)
    check(CALLS[-1][1].resume is None and r3.new_conversation, "new_conversation starts fresh")
    b._last_activity -= 11 * 60
    await b.ask("back again")
    check(CALLS[-1][1].resume is None, "session expires after the timeout")

    async def failing_query(prompt, options):
        yield ResultMessage(subtype="error_max_turns", duration_ms=1, duration_api_ms=1, is_error=True,
                            num_turns=10, session_id="s-err")
    brain_mod.query = failing_query
    r = await b.ask("do a hundred things")
    check(r.error == "error_max_turns" and "more steps" in r.reply, "max-turns error is spoken nicely")
    brain_mod.query = fake_query
    return b


def test_server(settings, b):
    print("server")
    from starlette.testclient import TestClient
    client = TestClient(create_app(settings, b))
    auth = {"Authorization": "Bearer " + "t" * 40}
    check(client.get("/health").json()["ok"], "health is open")
    check(client.post("/ask", json={"text": "hi"}).status_code == 401, "no token -> 401")
    check(client.post("/ask", json={"text": "hi"}, headers={"Authorization": "Bearer wrong"}).status_code == 401, "wrong token -> 401")
    r = client.post("/ask", json={"text": "hi"}, headers=auth)
    check(r.status_code == 200 and r.json()["reply"].startswith("Reply"), "JSON ask works")
    r = client.post("/ask?format=text", json={"text": "hi"}, headers=auth)
    check(r.headers["content-type"].startswith("text/plain") and r.text.startswith("Reply"), "format=text returns plain text")
    r = client.post("/ask", content="plain body", headers=auth)
    check(r.status_code == 200 and "] plain body" in CALLS[-1][0], "plain-text body accepted")
    check(client.post("/ask", json={"text": "  "}, headers=auth).status_code == 400, "empty text -> 400")
    check(client.post("/ask", content="{bad json", headers={**auth, "Content-Type": "application/json"}).status_code == 400, "bad JSON -> 400")
    client.post("/ask?new=1", json={"text": "x"}, headers=auth)
    check(CALLS[-1][1].resume is None, "?new=1 starts fresh")
    check(client.get("/status").status_code == 401, "status needs the token")
    st = client.get("/status", headers=auth).json()
    check(st["name"] == "Vesper" and st["model"] == "haiku" and st["session_active"] and st["asks"] >= 1,
          "status reports name, model and session")
    check(client.post("/reset", headers=auth).json()["ok"], "reset works")
    check(not client.get("/status", headers=auth).json()["session_active"], "reset ends the session")


def test_config_names():
    print("config")
    saved = dict(os.environ)
    try:
        os.environ.pop("VESPER_HOME_LABEL", None)
        os.environ["JARVIS_HOME_LABEL"] = "Old label"
        check(Settings.from_env().home_label == "Old label", "phase-1 JARVIS_* settings still work")
        os.environ["VESPER_HOME_LABEL"] = "New label"
        check(Settings.from_env().home_label == "New label", "VESPER_* wins over JARVIS_*")
        s = Settings.from_env()
        check(s.name == "Vesper" and s.call_me == "", "default name, no nickname unless set")
    finally:
        os.environ.clear()
        os.environ.update(saved)


async def main():
    test_config_names()
    settings = Settings.from_env()
    check(settings.printers == {"trident": "http://trident.test:7125", "delta": "http://delta.test:7125"}, "printers parsed")
    await test_tools(settings)
    await test_alerts(settings)
    b = await test_brain(settings)
    return settings, b


if __name__ == "__main__":
    settings, b = asyncio.run(main())
    test_server(settings, b)
    print(f"\nAll {PASS} checks passed.")
