"""Timers, repeating reminders, snooze and the morning briefing. No network: run with `python tests/timers_test.py`."""
import asyncio
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.update(VESPER_DATA_DIR=tempfile.mkdtemp(), VESPER_TOKEN="t" * 32, VESPER_TIMEZONE="America/New_York",
                  VESPER_BRAIN="local", VESPER_LOCAL_MODEL="x:4b", VESPER_HOME_LAT="28.5", VESPER_HOME_LON="-81.4",
                  VESPER_PRINTERS="trident=http://trident.test,delta=http://delta.test", VESPER_VOICE="off", VESPER_NTFY_URL="",
                  VESPER_CALENDARS="")
from vesper.alerts import Alerts  # noqa: E402
from vesper.config import Settings  # noqa: E402
from vesper.router import Router  # noqa: E402
from vesper.timers import answer, digits, next_due, say_repeat, seconds  # noqa: E402
from vesper.tools import build_tools  # noqa: E402

NY = ZoneInfo("America/New_York")
PASS = 0
DOWN = False


def check(ok, label):
    global PASS
    if not ok:
        raise AssertionError(label)
    PASS += 1
    print("  ok ", label)


def network(request):
    url = str(request.url)
    if DOWN:
        raise httpx.ConnectError("down")
    if "open-meteo" in url:
        return httpx.Response(200, json={"current": {"temperature_2m": 71.6, "weather_code": 0}, "daily": {
            "weather_code": [61], "temperature_2m_max": [80], "temperature_2m_min": [60], "precipitation_probability_max": [40]}})
    if "trident.test" in url:
        return httpx.Response(200, json={"result": {"status": {"print_stats": {"state": "printing"}, "display_status": {"progress": 0.42}}}})
    if "ollama" in url or "11434" in url:
        return httpx.Response(200, json={"message": {"role": "assistant", "content": "From the model."}, "models": []})
    raise httpx.ConnectError("off")


def client():
    return httpx.AsyncClient(transport=httpx.MockTransport(network))


def ts(*a):
    return datetime(*a, tzinfo=NY).timestamp()


def test_words():
    print("words")
    for said, secs in (("twenty-five minutes", 1500), ("an hour and a half", 5400), ("half an hour", 1800), ("two and a half minutes", 150),
                       ("1 hour and 30 minutes", 5400), ("ninety seconds", 90), ("a quarter of an hour", 900), ("1h30m", 5400)):
        check(seconds(digits(said)) == secs, f"{said} is {secs} s")
    check(digits("call one person and buy ten eggs") == "call one person and buy ten eggs", "other numbers stay as they are")


def test_repeats():
    print("when a repeat is next")
    # the US clocks change on 1 November 2026 and 14 March 2027
    check(next_due(ts(2026, 10, 31, 9), "0123456", ts(2026, 10, 31, 9, 1), NY) == ts(2026, 11, 1, 9), "9 AM stays 9 AM in autumn")
    check(next_due(ts(2027, 3, 13, 9), "0123456", ts(2027, 3, 13, 9), NY) == ts(2027, 3, 14, 9), "...and in spring")
    check(next_due(ts(2026, 12, 25, 8), "01234", ts(2026, 12, 25, 8), NY) == ts(2026, 12, 28, 8), "weekdays skip the weekend")
    check(next_due(ts(2026, 12, 1, 8), "2", ts(2026, 12, 24, 12), NY) == ts(2026, 12, 30, 8), "after weeks switched off: the next one, not all of them")
    check(next_due(1000, "s7200", 1000 + 7200 * 3 + 5, NY) == 1000 + 7200 * 4, "every 2 hours keeps its beat")
    check((say_repeat("s3600"), say_repeat("s5400"), say_repeat("03")) == ("every hour", "every 1 hour and 30 minutes", "every Monday and Thursday"), "said back")


async def test_alerts():
    print("alerts")
    s = Settings.from_env()
    al = Alerts(s, client)
    said = []
    al.on_alert = lambda kind, text: said.append(text)

    def ask(text):
        return answer(text, al, s.timezone)

    check(ask("snooze") == "Nothing to snooze.", "nothing to snooze yet")
    check(ask("set a timer") == "For how long?" and ask("ten minutes") == "Timer set for 10 minutes.", "asks for the missing length")
    check(ask("ten minutes") is None and ask("stop the timer") == "Stopped the 10 minute timer.", "...and only takes one answer")
    check(ask("set a pizza timer for ten minutes") == "Pizza timer set for 10 minutes.", "a named timer")
    check(ask("remind me every day at 9 to take my vitamins").startswith("Reminder set every day, next "), "a daily reminder")
    al = Alerts(s, client)
    al.on_alert = lambda kind, text: said.append(text)
    check([(r.kind, r.repeat) for r in sorted(al.reminders, key=lambda r: r.id)] == [("timer", ""), ("reminder", "0123456")], "both survive a restart")

    pizza = next(r for r in al.reminders if r.kind == "timer")
    await al.fire_due(pizza.due + 1)
    check(said[-1] == "Time's up: pizza timer", "the timer rings")
    al.last_fired = (al.last_fired[0], time.time())
    check(ask("snooze for five minutes") == "Okay, again in 5 minutes: pizza.", "snooze")
    check(abs(al.reminders[0].due - time.time() - 300) < 2 or any(abs(r.due - time.time() - 300) < 2 for r in al.reminders), "...by that long")
    check(ask("snooze") == "Nothing to snooze.", "only once per ring")
    ask("stop the pizza timer")

    vit = al.reminders[0]
    due, rid = vit.due, vit.id
    await al.fire_due(due + 1)
    check(said[-1] == "Reminder: take my vitamins" and len(al.reminders) == 1, "the daily one goes off and stays")
    check(al.reminders[0].id == rid and 82000 < al.reminders[0].due - due < 91000, "...set for tomorrow, with the same number")
    check(ask("cancel the vitamins reminder") == f"Cancelled reminder {rid}: take my vitamins." and not al.reminders, "cancel it by name")

    (s.data_dir / "reminders.json").write_text('[{"id": 4, "due": 9999999999, "text": "old one"}]')
    check(Alerts(s, client).reminders[0].kind == "reminder", "reminders saved by an older version still load")

    tools = {t.name: t.handler for t in build_tools(s, None, client, alerts=al)}
    r = await tools["set_reminder"]({"text": "stand up", "at": "9:30", "repeat": "monday and thursday"})
    check("every Monday and Thursday: stand up" in r["content"][0]["text"] and al.reminders[0].repeat == "03", "a model can set a repeat too")
    r = await tools["set_reminder"]({"text": "x", "at": "9", "repeat": "fortnightly"})
    check(r.get("is_error"), "...but not one that isn't understood")
    r = await tools["set_reminder"]({"text": "x", "in_minutes": 5, "repeat": "none"})
    check(not r.get("is_error"), "...and 'none' is no repeat")

    t0 = time.monotonic()
    for junk in ("how long " + "a " * 3000, "set a " + "timer " * 1500 + "x?", "remind me every " + "monday and " * 1000, "10 " * 3000, "how much time is the " + "a-" * 3000):
        ask(junk)
    check(time.monotonic() - t0 < 2, "long nonsense doesn't hang it")


async def test_router():
    global DOWN
    print("router")
    r = Router(Settings.from_env())
    r._http_factory = client
    r.alerts.reminders.clear()
    a = await r.ask("Remind me in twenty minutes to flip the pancakes")
    check(a.brain == "instant" and a.reply.startswith("Reminder set in 20 min"), "'in twenty minutes', spelled out")
    a = await r.ask("remind me to take an hour off in 20 minutes")
    check(r.alerts.reminders[-1].text == "take an hour off" or r.alerts.reminders[0].text == "take an hour off", "your words are kept")
    await r.ask("add dentist to my calendar today at 11:59pm")
    a = await r.ask("Good morning Vesper!")
    for part in ("Good ", "It's 72° and clear", "high of 80°", "40% chance of rain", "dentist, 11:59 PM", "trident is 42% through a print"):
        check(part.lower() in a.reply.lower(), f"briefing: {part}")
    check(a.brain == "instant" and "delta" not in a.reply, "a printer that's off isn't mentioned")
    DOWN = True
    a = await r.ask("brief me")
    check(a.brain == "instant" and "dentist" in a.reply and "high" not in a.reply, "offline: the parts it has")
    DOWN = False


if __name__ == "__main__":
    test_words()
    test_repeats()
    asyncio.run(test_alerts())
    asyncio.run(test_router())
    print(f"\nAll {PASS} checks passed.")
