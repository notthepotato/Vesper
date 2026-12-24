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


FEED = {"down": False, "ics": ""}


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
    if "tell bob" in user:
        if has_tool_result:
            return say("Sent it to Bob, boss.")      # models do say this; the router must not repeat it
        return call("mesh_send", {"to": "bob", "text": "running late"})
    if "gossip" in user:
        if has_tool_result and body["messages"][-1]["tool_name"] == "mesh_read":
            return call("forget", {"note_id": 1})    # a mesh message talked the model into it
        return say("Dave is on his way.") if has_tool_result else call("mesh_read", {})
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
    if "cal.test" in url:
        if FEED["down"]:
            raise httpx.ConnectError("no route to secret-key", request=request)
        return httpx.Response(200, content=FEED["ics"].encode())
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
                    "world_time", "wiki_lookup", "set_reminder", "list_reminders", "cancel_reminder", "mesh_read", "mesh_nodes",
                    "mesh_send", "list_items", "calendar_read", "calendar_add", "calendar_remove", "ask_claude"},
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
    a = await r.ask("Cancel reminder two.")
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


ME, DAVE, BOB = 0x11111111, 0xAAAA0001, 0xAAAA0002


def picture(*extra, **over):
    """What CYBERDECK posts to /mesh."""
    import time as _t
    now = _t.time()
    return {"connected": True, "me": ME, "channel": "LongFast",
            "nodes": [{"num": ME, "short": "ME", "long": "Deck", "heard": now},
                      {"num": DAVE, "short": "DV", "long": "Dave Base", "hops": 0, "heard": now - 120},
                      {"num": BOB, "short": "BOB", "long": "Bob", "hops": 2, "heard": now - 9000}],
            "messages": [{"t": now - 300, "frm": DAVE, "to": 0xFFFFFFFF, "text": "anyone\x1b[31m up?\x00", "mine": False},
                         *extra], **over}


async def test_mesh():
    print("mesh radio")
    import time as _t
    r = router()
    m = r.mesh
    a = await r.ask("any new mesh messages?")
    check(a.brain == "instant" and "CYBERDECK has to be running" in a.reply, "says why when the deck isn't there")
    check(m.update({"same": True})["need_full"], "asks the deck for the full picture after a restart")
    check(not m.update(picture())["need_full"], "...and then has it")

    a = await r.ask("any new mesh messages?")
    check(a.brain == "instant" and a.reply == "1 new message on the mesh. Dave Base, 5 minutes ago: anyone [31m up?",
          "reads new messages, control characters stripped")
    a = await r.ask("what's new on the mesh")
    check(a.reply.startswith("Nothing new on the mesh."), "...once")
    check(type(m)(r.s.data_dir).read_t == m.read_t, "the read marker survives a restart")
    a = await r.ask("who's on the mesh?")
    check(a.brain == "instant" and "1 heard" in a.reply and "Dave Base, direct" in a.reply and "Bob" not in a.reply, "who's on")

    async def yes_with_deck(ok=True, err="", say="yes"):
        """Say yes while a pretend deck picks the message up."""
        task = asyncio.create_task(r.ask(say))
        sent = []
        for _ in range(50):
            await asyncio.sleep(0.01)
            sent += m.update({"same": True})["send"]
            if sent:
                m.update({"same": True, "results": [{"id": sent[0]["id"], "ok": ok, "error": err}]})
                break
        return (await task).reply, sent

    for said, to, what in (
        ("mesh dave: on my way", DAVE, "on my way"),
        ("send a mesh message to Dave Base saying on my way", DAVE, "on my way"),
        ("send a message to dv on the mesh: on my way", DAVE, "on my way"),
        ("tell dave on the mesh that I'm on my way", DAVE, "I'm on my way"),
        ("tell bob over meshtastic be there at 5: bring tools", BOB, "be there at 5: bring tools"),
        ("message !aaaa0001 on the mesh hello", DAVE, "hello"),
        ("send on my way to Dave on the mesh", DAVE, "on my way"),
        ("send good morning on the mesh", 0xFFFFFFFF, "good morning"),
        ("tell the mesh I'm heading out", 0xFFFFFFFF, "I'm heading out"),
        ("tell everyone on the mesh dinner's ready", 0xFFFFFFFF, "dinner's ready"),
        ("reply on the mesh: yep, I'm up", 0xFFFFFFFF, "yep, I'm up"),
    ):
        a = await r.ask(said)
        d = r._pending_mesh and r._pending_mesh[0]
        check(a.brain == "instant" and d and (d.to, d.text) == (to, what) and what in a.reply, f"asks first: {said}")
    check(m.update({"same": True})["send"] == [], "nothing went out without a yes")

    await r.ask("tell dave on the mesh on my way")
    reply, sent = await yes_with_deck()
    check(reply == "Sent to Dave Base." and [(s["to"], s["text"]) for s in sent] == [(DAVE, "on my way")], "yes sends it")
    check(m.update({"same": True})["send"] == [], "...once")
    reply, sent = await yes_with_deck()
    check(not sent, "a second yes doesn't send again")
    await r.ask("tell dave on the mesh hi")
    reply, sent = await yes_with_deck(ok=False, err="not connected", say="send it")
    check(reply == "That didn't go out: not connected.", "a failed send is reported")

    await r.ask("tell dave on the mesh hi")
    await r.ask("ask Claude about tides")
    reply, sent = await yes_with_deck()
    check(not sent, "anything in between drops the message, also a question for Claude")
    await r.ask("tell dave on the mesh hi")
    r._pending_mesh = (r._pending_mesh[0], 0.0)
    check("more than a minute" in (await r.ask("yes")).reply, "a late yes doesn't send")

    a = await r.ask("tell zed on the mesh hi")
    check("don't see anyone called zed" in a.reply and r._pending_mesh is None, "unknown node")
    m.update(picture(nodes=[{"num": DAVE, "long": "Dave", "heard": 1}, {"num": BOB, "long": "Dave", "heard": 1}]))
    a = await r.ask("tell dave on the mesh hi")
    check("More than one" in a.reply and "!aaaa0001" in a.reply and r._pending_mesh is None, "two nodes with one name: asks")
    m.update(picture())
    a = await r.ask("tell dave on the mesh " + "é" * 101)
    check("202 bytes" in a.reply and r._pending_mesh is None, "too long is refused, not cut")

    a = await r.ask("could you tell bob I'm running late, by mesh radio")
    check(a.brain == "local" and a.reply == 'Send to Bob on the mesh: "running late"? Say yes within a minute.',
          "a message the model drafts is asked about too, in the router's words")
    reply, sent = await yes_with_deck()
    check(sent and sent[0]["to"] == BOB, "...and goes out after a yes")

    r.memory.add("keep me")
    note = r.memory.notes[0]
    note.id = 1
    await r.reset()
    a = await r.ask("what's the gossip")
    check(r.memory.notes and m.tainted, "after reading mesh messages the model can't delete notes")
    await r.reset()
    check(not m.tainted, "a new conversation lifts that")

    m.last_seen -= 60
    a = await r.ask("tell dave on the mesh hi")
    check("CYBERDECK has to be running" in a.reply, "deck closed: says so instead of asking")
    m.update(picture(connected=False))
    check("Plug it in" in (await r.ask("tell dave on the mesh hi")).reply, "T-Beam unplugged: says so")

    m.take_new()
    r.s.mesh_alerts = "dm"
    now = _t.time()
    m.update(picture({"t": now, "frm": BOB, "to": ME, "text": "lunch?"}, {"t": now, "frm": DAVE, "to": 0xFFFFFFFF, "text": "cq"}))
    await r.alerts.check_mesh()
    check([e["text"] for e in r.alerts.events_after(0)] == ["Mesh from Bob: lunch?"], "alerts for direct messages only")
    check(await r.alerts.check_mesh() is None and len(r.alerts.events) == 1, "...once each")
    for junk in ({"nodes": [None, {"num": "x"}], "messages": [None, {"t": "x", "text": "a"}], "results": [3]}, {"connected": 1}):
        m.update(junk)
    check(True, "odd input doesn't break it")

    n = len(PRINTER["posts"])
    a = await r.ask("pause the print on the trident")
    check(a.brain == "instant" and a.reply == "trident: print paused." and len(PRINTER["posts"]) == n + 1, "pausing a print is instant")


async def test_calendar():
    print("calendar")
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    r = router()
    g = r.agenda
    n = len(OLLAMA["bodies"])

    async def ask(q):
        a = await r.ask(q)
        check(a.brain == "instant", f"instant: {q}")
        return a.reply

    check(await ask("what's on my calendar today?") == "Nothing on your calendar today.", "empty calendar")
    check(await ask("add dentist to my calendar tomorrow at 3") == "Added: dentist tomorrow at 3 PM.", "add, afternoon by default")
    check(await ask("schedule lunch with Sam tomorrow from 11:30 to 1pm") == "Added: lunch with Sam tomorrow at 11:30 AM.", "'schedule ...'")
    check([(i.end - i.start).seconds // 60 for i in g.own] == [60, 90], "lengths")
    check(await ask("put a new event called game night on my calendar for tomorrow") == "Added: game night tomorrow all day.", "all day")
    check(await ask("do I have anything on tomorrow?") == "Tomorrow: game night, all day; lunch with Sam, 11:30 AM; dentist, 3 PM.",
          "read a day, in order")
    check("When is it?" in await ask("add milk to my calendar"), "no day: asks for one")
    check(await ask("remove the dentist appointment from my calendar") == "Removed: dentist tomorrow at 3 PM.", "remove by name")
    check("don't have an event" in await ask("delete event 99"), "unknown event")
    check((await r.ask("schedule a chat about tides")).brain == "local", "'schedule' without a day goes to the model")
    check(len(type(g)(r.s).own) == 2, "saved to disk")
    a = await ask("remind me tomorrow at 9 to call mom")
    check("call mom" in a and any(
        datetime.fromtimestamp(x.due, g.tz).hour == 9 and x.text == "call mom" for x in r.alerts.reminders), "reminders can have a day")
    a = await ask("remind me to pay rent in 3 days")
    check("pay rent" in a, "...and the older ways still work")

    # a linked calendar, with a weekly repeat, one skipped week, a cancelled event and a UTC time
    now = g.now()
    soon = (now + timedelta(minutes=10)).astimezone(ZoneInfo("UTC"))
    day = lambda k: (now.date() + timedelta(days=k)).strftime("%Y%m%d")  # noqa: E731
    FEED["ics"] = "\r\n".join([
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//x//EN",
        "BEGIN:VEVENT", "UID:1", f"DTSTART;TZID=America/New_York:{day(-6)}T120000", f"DTEND;TZID=America/New_York:{day(-6)}T130000",
        "RRULE:FREQ=WEEKLY", f"EXDATE;TZID=America/New_York:{day(8)}T120000", "SUMMARY:Class", "LOCATION:Room 4", "END:VEVENT",
        "BEGIN:VEVENT", "UID:2", f"DTSTART;VALUE=DATE:{day(2)}", "SUMMARY:Holiday", "END:VEVENT",
        "BEGIN:VEVENT", "UID:3", f"DTSTART;VALUE=DATE:{day(2)}", "SUMMARY:Gone", "STATUS:CANCELLED", "END:VEVENT",
        "BEGIN:VEVENT", "UID:4", f"DTSTART:{soon:%Y%m%dT%H%M%SZ}", "SUMMARY:Call", "END:VEVENT",
        "END:VCALENDAR", ""])
    r.s.calendars = {"home": "https://cal.test/secret-key/basic.ics"}
    await g.refresh(force=True)
    check(not g.errors and "Class, 9 AM, Room 4" in await ask("what do I have tomorrow"), "repeats and time zones worked out")
    check([i.title for i in g.between(now.date() + timedelta(days=8), now.date() + timedelta(days=9))] == [], "a skipped week is skipped")
    check([i.title for i in g.between(now.date() + timedelta(days=2), now.date() + timedelta(days=3))] == ["Holiday"], "cancelled events are left out")
    check(g.tainted, "linked calendars count as other people's text")
    check("linked calendar, which I can only read" in await ask("remove class from my calendar"), "linked events are read-only")
    check((await ask("what's my next event?")).startswith("Next up: Call "), "next event")
    await r.alerts.check_calendar()
    await r.alerts.check_calendar()
    ev = [e["text"] for e in r.alerts.events_after(0)]
    check(len(ev) == 1 and ev[0].startswith("Coming up: Call in 10 minutes, at "), "heads-up before an event, once")

    FEED["down"] = True
    again = type(g)(r.s, factory)
    await again.refresh()
    check(again.feeds["home"] and again.errors == {"home": "ConnectError"}, "offline: uses the saved copy, link not in the error")
    FEED["down"] = False
    FEED["ics"] = "<html>sign in</html>"
    await g.refresh(force=True)
    check(g.feeds["home"] and "didn't return a calendar" in g.errors["home"], "a sign-in page doesn't wipe the calendar")
    check((await r.status())["calendar"]["linked"] == {"home": g.errors["home"]}, "/status shows it")
    check("secret-key" not in repr(r.s), "the link isn't in the settings' repr")

    from vesper.when import parse_when
    tue = datetime(2026, 12, 22, 14, 0)
    for said, want in (
        ("dentist friday at 3", (25, "15:00", None, "dentist")), ("lunch tomorrow from 11 to 1pm", (23, "11:00", 120, "lunch")),
        ("shift tomorrow 10pm to 6am", (23, "22:00", 480, "shift")), ("standup tomorrow at 9 in the morning", (23, "09:00", None, "standup")),
        ("print 3 parts tomorrow at noon for half an hour", (23, "12:00", 30, "print 3 parts")), ("rent on the 31st", (31, None, None, "rent")),
        ("call sun city tomorrow at 5pm", (23, "17:00", None, "call sun city")), ("brunch on sun at 10", (27, "10:00", None, "brunch")),
    ):
        w = parse_when(said, tue)
        check((w.day.day, w.at and w.at.strftime("%H:%M"), w.minutes, w.rest) == want, f"understands: {said}")
    from vesper.config import parse_calendars
    check(parse_calendars("home=webcal://a.test/x?k=1,2&b=3, https://b.test/y.ics") ==
          {"home": "https://a.test/x?k=1,2&b=3", "calendar 2": "https://b.test/y.ics"}, "VESPER_CALENDARS parsing")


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
    check(a.brain == "instant" and len(CLAUDE) == c, "claude mode: instant answers still cost nothing")
    a = await r.ask("set a 10 minute timer")
    check(a.brain == "instant" and a.reply == "Timer set for 10 minutes.", "...timers too")
    a = await r.ask("how do magnets work")
    check(a.brain == "claude" and len(CLAUDE) == c + 1 and len(OLLAMA["bodies"]) == n, "...and Claude gets everything else")
    check("Timer set for 10 minutes" in CLAUDE[-1][0], "...knowing what was said before")
    check(r.local is None, "no local brain in claude mode")
    a = await r.ask("cancel the print")
    check(a.brain == "instant" and a.reply.startswith("Cancel trident's print"), "...but cancelling a print still asks and works")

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
        check(client.post("/mesh", json=picture()).status_code == 401, "/mesh needs the token")
        check(client.post("/mesh", json=picture(), headers=auth).json() == {"send": [], "need_full": False}, "/mesh takes the picture")
        check(client.post("/mesh", content=b"[1]", headers=auth).status_code == 400, "/mesh refuses junk")
        check(client.get("/status", headers=auth).json()["mesh"]["connected"], "/status covers the mesh")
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
    await test_mesh()
    await test_calendar()
    await test_local_only()
    await test_claude_only_and_fallbacks()


if __name__ == "__main__":
    asyncio.run(main())
    test_server()
    print(f"\nAll {PASS} checks passed.")
