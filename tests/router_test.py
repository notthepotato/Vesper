"""Offline test of the three-tier router: instant answers, the local model (a fake Ollama) and Claude
(a fake Agent SDK). Nothing real is called.

    .venv/bin/python tests/router_test.py
"""

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.update(
    {
        "VESPER_TOKEN": "t" * 40,
        "VESPER_DATA_DIR": tempfile.mkdtemp(),
        "VESPER_PRINTERS": "trident=http://trident.test:7125",
        "VESPER_HOME_LAT": "36.17",
        "VESPER_HOME_LON": "-115.14",
        "VESPER_HOME_LABEL": "Las Vegas",
        "VESPER_LOCAL_MODEL": "huihui_ai/qwen3.5-abliterated:4B",
        "CLAUDE_CODE_OAUTH_TOKEN": "fake",
    }
)

from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock  # noqa: E402

import vesper.brain as brain_mod  # noqa: E402
from vesper.config import Settings  # noqa: E402
from vesper.router import Router  # noqa: E402
from vesper.server import create_app  # noqa: E402

PASS = 0


def check(cond, label):
    global PASS
    if not cond:
        raise AssertionError(label)
    PASS += 1
    print(f"  ok  {label}")


# ---------------------------------------------------------------- fake Claude

CLAUDE = []


CLAUDE_FAIL = {"on": False}


async def fake_query(prompt, options):
    CLAUDE.append((prompt, options))
    n = len(CLAUDE)
    if CLAUDE_FAIL["on"]:
        from claude_agent_sdk import ClaudeSDKError
        raise ClaudeSDKError("Authentication error: not logged in")
    yield AssistantMessage(content=[TextBlock(text=f"Claude answer {n}.")], model="haiku")
    yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                        session_id=f"c{n}", total_cost_usd=0.002, result=f"Claude answer {n}.")


brain_mod.query = fake_query

# ---------------------------------------------------------------- fake Ollama + weather

OLLAMA = {"bodies": [], "down": False, "no_tools": False}
PRINTER = {"state": "printing", "posts": []}


def last_user(body):
    return next(m["content"] for m in reversed(body["messages"]) if m["role"] == "user")


def ollama_chat(body):
    if OLLAMA["no_tools"] and "tools" in body:
        return httpx.Response(400, json={"error": f"{body['model']} does not support tools"})
    OLLAMA["bodies"].append(body)
    user = last_user(body).lower()
    has_tool_result = body["messages"][-1]["role"] == "tool"

    def say(text):
        return httpx.Response(200, json={"message": {"role": "assistant", "content": text}, "done": True})

    def call(name, args):
        return httpx.Response(200, json={"message": {"role": "assistant", "content": "", "tool_calls": [
            {"function": {"name": name, "arguments": args}}]}, "done": True})

    if "warm-up" in user:
        return say("hi")
    if "weather" in user:
        if has_tool_result:
            return say("Clear and seventy-two out there.")
        return call("weather", {"place": ""})
    if "quantum" in user:
        return call("ask_claude", {"why": "hard physics"})
    if "pass" in user:
        if "tools" in body and not any(t["function"]["name"] == "ask_claude" for t in body["tools"]):
            return say("Best guess from memory: probably fine.")
        if "can't be reached" in body["messages"][0]["content"]:
            return say("Best guess from memory: probably fine.")
        return say("ESCALATE")
    if "think" in user:
        return say("<think>hmm</think>Thought about it.")
    return say("Evening. What do you need?")


def handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if "127.0.0.1:11434" in url:
        if OLLAMA["down"]:
            raise httpx.ConnectError("refused", request=request)
        if url.endswith("/api/tags"):
            return httpx.Response(200, json={"models": [{"name": "huihui_ai/qwen3.5-abliterated:4B",
                                                         "model": "huihui_ai/qwen3.5-abliterated:4B"}]})
        if url.endswith("/api/chat"):
            return ollama_chat(json.loads(request.content))
    if "trident.test" in url:
        if request.method == "POST":
            PRINTER["posts"].append(url)
            return httpx.Response(200, json={"result": "ok"})
        return httpx.Response(200, json={"result": {"status": {"print_stats": {
            "state": PRINTER["state"], "filename": "benchy.gcode"}}}})
    if "geocoding-api.open-meteo.com" in url:
        return httpx.Response(200, json={"results": [{"name": "Tokyo", "latitude": 35.7, "longitude": 139.7}]})
    if "api.open-meteo.com" in url:
        return httpx.Response(200, json={
            "current": {"temperature_2m": 71.6, "apparent_temperature": 70.2, "weather_code": 0, "wind_speed_10m": 4},
            "daily": {"time": ["2026-12-14"], "weather_code": [0], "temperature_2m_max": [74],
                      "temperature_2m_min": [50], "precipitation_probability_max": [0]},
        })
    return httpx.Response(404)


def factory():
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def router(mode=None):
    if mode:
        os.environ["VESPER_BRAIN"] = mode
    else:
        os.environ.pop("VESPER_BRAIN", None)
    return Router(Settings.from_env(), http_factory=factory)


# ---------------------------------------------------------------- tests

async def test_auto():
    print("auto")
    r = router()
    check(r.s.brain == "auto", "a local model makes auto the default")

    n = len(OLLAMA["bodies"])
    a = await r.ask("what time is it?")
    check(a.brain == "instant" and a.reply.startswith("It's ") and len(OLLAMA["bodies"]) == n, "time needs no model")
    a = await r.ask("remember that the Trident has the 0.6 nozzle on")
    check(a.brain == "instant" and "note 1" in a.reply and r.memory.notes[0].text.startswith("the Trident"),
          "remember is instant")
    a = await r.ask("what do you remember")
    check(a.brain == "instant" and "0.6 nozzle" in a.reply, "listing notes is instant")

    a = await r.ask("hello there")
    body = OLLAMA["bodies"][-1]
    check(a.brain == "local" and a.reply.startswith("Evening"), "small talk stays local")
    check(body["think"] is False and body["keep_alive"] == "24h" and body["stream"] is False, "no thinking, kept loaded")
    names = {t["function"]["name"] for t in body["tools"]}
    check(names == {"remember", "forget", "weather", "printer_status", "printer_action", "calculate", "deck_status",
                    "world_time", "wiki_lookup", "set_reminder", "list_reminders", "cancel_reminder", "ask_claude"},
          "local model gets the tools")
    check("calculate for every bit of arithmetic" in body["messages"][0]["content"], "...and is told to use the calculator")
    check("0.6 nozzle" in body["messages"][0]["content"], "saved notes are in the local prompt")
    check(any("remember that the Trident" in m["content"] for m in body["messages"][1:-1]),
          "earlier exchanges are in the local history")

    a = await r.ask("how's the weather?")
    tool_msgs = [m for m in OLLAMA["bodies"][-1]["messages"] if m["role"] == "tool"]
    check(a.brain == "local" and "seventy-two" in a.reply, "weather answered locally")
    check(tool_msgs and "Las Vegas now: clear, 72" in tool_msgs[-1]["content"], "the weather tool really ran")

    c = len(CLAUDE)
    a = await r.ask("explain quantum tunnelling simply")
    check(a.brain == "claude" and len(CLAUDE) == c + 1 and "hard physics" in (a.routed or ""),
          "the local model can hand over to Claude")
    prompt = CLAUDE[-1][0]
    check("answered on-device" in prompt and "User: hello there" in prompt, "Claude sees what happened locally")
    check(r.local.history[-1]["content"].startswith("Claude answer"), "Claude's answer joins the local history")

    a = await r.ask("this is a pass")
    check(a.brain == "claude" and "passed" in a.routed, "ESCALATE reply goes to Claude")
    check("answered on-device" not in CLAUDE[-1][0], "context isn't repeated once Claude has seen it")

    CLAUDE_FAIL["on"] = True
    a = await r.ask("this is a pass too")
    body = OLLAMA["bodies"][-1]
    check(a.brain == "local" and a.reply.startswith("Best guess") and "Claude unavailable" in a.routed,
          "Claude down -> the local model answers anyway")
    check("ask_claude" not in {t["function"]["name"] for t in body["tools"]} and "can't be reached" in body["messages"][0]["content"],
          "...without the hand-over tool, told Claude is away")
    a = await r.ask("Ask Claude about tides")
    check(a.brain == "local", "...even when you asked for Claude")
    CLAUDE_FAIL["on"] = False

    n = len(OLLAMA["bodies"])
    a = await r.ask("search the latest Voron news")
    check(a.brain == "claude" and len(OLLAMA["bodies"]) == n and a.routed == "needs the web",
          "web questions skip the local model")
    a = await r.ask("Ask Claude, what's the integral of x squared?")
    check(a.brain == "claude" and CLAUDE[-1][0].endswith("] what's the integral of x squared?"),
          "'ask Claude' goes straight to Claude, without the prefix")

    a = await r.ask("think it over")
    check(a.reply == "Thought about it.", "stray <think> blocks are stripped")

    OLLAMA["down"] = True
    a = await r.ask("hello again")
    check(a.brain == "claude" and "local model down" in a.routed, "Ollama down -> Claude takes over")
    st = await r.status()
    check(st["local_up"] is False and "isn't running" in st["local_error"], "status shows Ollama down")
    OLLAMA["down"] = False
    st = await r.status()
    check(st["local_up"] is True and st["brain_mode"] == "auto", "status shows Ollama back")
    check(st["answered"]["instant"] == 3 and st["answered"]["local"] >= 3 and st["claude_asks"] == len(CLAUDE) - c + 0,
          "status counts who answered")

    await r.reset()
    await r.ask("explain quantum again")
    check(CLAUDE[-1][1].resume is None, "reset starts a fresh Claude session too")
    check(r.local.history[-2]["content"].endswith("explain quantum again"), "reset clears the local history")


async def test_reminders_and_cancel():
    print("reminders / cancelling a print")
    r = router()
    n = len(OLLAMA["bodies"])
    a = await r.ask("remind me in 20 minutes to check the print")
    check(a.brain == "instant" and a.reply.startswith("Reminder set in 20 min (") and "check the print" in a.reply,
          "'remind me in 20 minutes to ...' is instant")
    a = await r.ask("remind me to take the pizza out in 1h30m")
    check(a.brain == "instant" and "take the pizza out" in a.reply and abs(r.alerts.reminders[-1].due - r.alerts.reminders[0].due - 70 * 60) < 5,
          "'remind me to ... in 1h30m'")
    a = await r.ask("remind me at 5pm to call mom")
    check(a.brain == "instant" and "call mom" in a.reply, "'remind me at 5pm to ...'")
    a = await r.ask("what are my reminders")
    check(a.brain == "instant" and a.reply.count("Reminder ") == 3, "listing reminders is instant")
    a = await r.ask("cancel reminder 2")
    check(a.brain == "instant" and a.reply == "Cancelled reminder 2." and len(r.alerts.reminders) == 2, "cancel reminder 2")
    check(len(OLLAMA["bodies"]) == n, "none of that touched the model")
    a = await r.ask("remind me sometime to stretch")
    check(a.brain == "local", "a reminder without a time goes to the model")

    posts = len(PRINTER["posts"])
    a = await r.ask("cancel the print on the trident")
    check(a.brain == "instant" and a.reply.startswith("Cancel trident's print benchy.gcode?") and len(PRINTER["posts"]) == posts,
          "cancelling a print asks first")
    a = await r.ask("yes, cancel it")
    check(a.reply == "trident: print cancelled." and PRINTER["posts"][-1].endswith("/printer/print/cancel"),
          "...and cancels after a yes")
    await r.ask("cancel the print")
    await r.ask("hello there")
    a = await r.ask("yes")
    check(len(PRINTER["posts"]) == posts + 1 and a.brain == "local", "anything else in between drops the pending cancel")
    await r.ask("cancel the print")
    r._pending_cancel = (r._pending_cancel[0], r._pending_cancel[1], 0.0)   # the minute ran out
    a = await r.ask("yes")
    check("more than a minute" in a.reply and len(PRINTER["posts"]) == posts + 1, "a late yes doesn't cancel")
    PRINTER["state"] = "standby"
    a = await r.ask("cancel the print")
    check("Nothing is printing" in a.reply, "nothing printing, nothing to cancel")
    PRINTER["state"] = "printing"
    st = await r.status()
    check(st["alerts"]["reminders"] == 2 and st["alerts"]["push"] is False, "status reports reminders")


async def test_local_only():
    print("local only")
    r = router("local")
    c = len(CLAUDE)
    a = await r.ask("explain quantum field theory")
    check(a.brain == "local" and "switched off" in a.reply and len(CLAUDE) == c, "local mode never calls Claude")
    a = await r.ask("search the latest news")
    check(len(CLAUDE) == c, "web words don't reach Claude in local mode")
    a = await r.ask("ask claude about tides")
    check(len(CLAUDE) == c and "switched off" in a.reply, "'ask Claude' is politely refused")
    OLLAMA["down"] = True
    a = await r.ask("hello")
    check(a.brain == "local" and a.error and "Ollama" in a.reply, "local mode says when Ollama is down")
    OLLAMA["down"] = False


async def test_claude_only_and_fallbacks():
    print("claude only / fallbacks")
    r = router("claude")
    n, c = len(OLLAMA["bodies"]), len(CLAUDE)
    a = await r.ask("what time is it")
    check(a.brain == "claude" and len(CLAUDE) == c + 1 and len(OLLAMA["bodies"]) == n, "claude mode sends everything")
    check(r.local is None, "no local brain in claude mode")

    os.environ.pop("VESPER_LOCAL_MODEL")
    check(router("auto").s.brain == "claude", "auto without a model falls back to claude")
    os.environ["VESPER_LOCAL_MODEL"] = "huihui_ai/qwen3.5-abliterated:4B"

    OLLAMA["no_tools"] = True
    r = router()
    a = await r.ask("hello there")
    body = OLLAMA["bodies"][-1]
    check(a.brain == "local" and "tools" not in body and not r.local.native_tools, "models without tool calls still work")
    check("ESCALATE" in body["messages"][0]["content"], "...using the ESCALATE prompt instead")
    a = await r.ask("this one I pass")
    check(a.brain == "claude", "...and can still hand over")
    OLLAMA["no_tools"] = False


def test_server():
    print("server")
    from starlette.testclient import TestClient
    r = router()
    with TestClient(create_app(r.s, r)) as client:   # runs the warm-up
        auth = {"Authorization": "Bearer " + "t" * 40}
        j = client.post("/ask", json={"text": "hello"}, headers=auth).json()
        check(j["brain"] == "local" and j["reply"].startswith("Evening"), "/ask reports which brain answered")
        st = client.get("/status", headers=auth).json()
        check(st["brain_mode"] == "auto" and st["local_model"].endswith(":4B") and st["local_up"], "/status covers the local model")
        check(client.get("/events").status_code == 401, "/events needs the token")
        import time as _t
        r.alerts.add(_t.time() - 1, "stand up")
        for _ in range(50):                      # the alerts loop runs in the server
            ev = client.get("/events?after=0", headers=auth).json()
            if ev["events"]:
                break
            _t.sleep(0.1)
        check(ev["events"] and ev["events"][-1]["text"] == "Reminder: stand up" and ev["last"] == ev["events"][-1]["id"],
              "the server fires reminders and /events returns them")
        check(client.get(f"/events?after={ev['last']}", headers=auth).json()["events"] == [], "/events?after= skips old ones")
    check(any("warm-up" in last_user(b) and b["options"].get("num_predict") == 1 for b in OLLAMA["bodies"]),
          "the server warms the model up at start")


async def main():
    await test_auto()
    await test_reminders_and_cancel()
    await test_local_only()
    await test_claude_only_and_fallbacks()


if __name__ == "__main__":
    asyncio.run(main())
    test_server()
    print(f"\nAll {PASS} checks passed.")
