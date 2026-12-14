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

def fake_network(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if "geocoding-api.open-meteo.com" in url:
        if "Nowhere" in url:
            return httpx.Response(200, json={})
        return httpx.Response(200, json={"results": [{"name": "Tokyo", "admin1": "Tokyo", "latitude": 35.7, "longitude": 139.7}]})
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
    check(set(tools) == {"remember", "forget", "weather", "printer_status"}, "four tools registered")

    r = await tools["remember"]({"text": "Trident has the 0.6 nozzle"})
    check("note 1" in r["content"][0]["text"], "remember saves note 1")
    check("Trident has the 0.6 nozzle" in mem.as_prompt_block(), "note shows in prompt block")
    check(MemoryStore(TMP / "mem-test.json").notes[0].text == "Trident has the 0.6 nozzle", "note persists to disk")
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
    check(set(opts.allowed_tools) == {"WebSearch", "mcp__vesper__remember", "mcp__vesper__forget",
                                      "mcp__vesper__weather", "mcp__vesper__printer_status"}, "allowed tools list")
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
    b = await test_brain(settings)
    return settings, b


if __name__ == "__main__":
    settings, b = asyncio.run(main())
    test_server(settings, b)
    print(f"\nAll {PASS} checks passed.")
