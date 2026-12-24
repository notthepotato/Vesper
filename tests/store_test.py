"""Saved data: a dead battery mid-save, damaged files, a full disk, and backup.sh. Run with `python tests/store_test.py`."""
import asyncio
import errno
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
HOME = Path(tempfile.mkdtemp())
os.environ.update(VESPER_DATA_DIR=str(HOME / ".vesper"), VESPER_TOKEN="t" * 32, VESPER_TIMEZONE="America/New_York", VESPER_BRAIN="local",
                  VESPER_LOCAL_MODEL="x:4b", VESPER_PRINTERS="", VESPER_VOICE="off", VESPER_NTFY_URL="", VESPER_CALENDARS="")
from vesper import store  # noqa: E402
from vesper.config import Settings  # noqa: E402
from vesper.router import Router  # noqa: E402

PASS = 0


def check(ok, label):
    global PASS
    if not ok:
        raise AssertionError(label)
    PASS += 1
    print("  ok ", label)


def test_power_cut():
    print("power cuts")
    p = Path(tempfile.mkdtemp()) / "x.json"
    store.save(p, {"n": 1})
    store.save(p, {"n": 2})
    # die at every step of the next save: what's loaded is always a whole version, never nothing
    for step in ("os.fsync", "pathlib.Path.replace"):
        for nth in (1, 2):
            calls = []
            real = os.fsync if step == "os.fsync" else Path.replace

            def dies(*a):
                calls.append(a)
                if len(calls) == nth:
                    raise KeyboardInterrupt        # nothing catches this, like a battery
                return real(*a)
            with mock.patch(step, dies if step == "os.fsync" else lambda self, to: dies(self, to)):
                try:
                    store.save(p, {"n": 3})
                except KeyboardInterrupt:
                    pass
            got = store.load(p, lambda d: d["n"])
            check(got in (2, 3), f"cut at {step} number {nth}: still have a version ({got})")
            store.save(p, {"n": 2})
            store.save(p, {"n": 2})


async def test_damage():
    print("damaged files")
    r = Router(Settings.from_env())
    for q in ("remember the spare key is in the blue box", "add milk to my shopping list", "add tea to my shopping list",
              "remind me in 2 hours to stretch", "remind me in 3 hours to eat", "add dentist to my calendar in 3 days at 3pm",
              "add gym to my calendar in 4 days at 3pm", "remember the printer is loud"):
        a = await r.ask(q)
        check(a.brain == "instant" and not a.error, q)
    d = HOME / ".vesper"
    for junk in (b"", b"\0" * 300, b"\xff\xfe\x80junk", b"[1, 2", b'"text"', b"{}", b"null"):
        before = {f: f.read_bytes() for f in d.glob("*.json*")}
        for name in ("memory", "lists", "reminders", "calendar"):
            (d / f"{name}.json").write_bytes(junk)
        r = Router(Settings.from_env())
        check(len(r.memory.notes) >= 1 and "milk" in r.lists.lists["shopping"] and len(r.alerts.reminders) >= 1 and len(r.agenda.own) >= 1,
              f"{junk[:8]!r}: starts, with the save before the last one")
        for f in d.glob("*.json*"):
            f.unlink()
        for f, data in before.items():
            f.write_bytes(data)
    rows = json.loads((d / "reminders.json").read_text())
    (d / "reminders.json").write_text(json.dumps([{"id": "?"}] + rows))
    check(len(Router(Settings.from_env()).alerts.reminders) == 2, "one bad row doesn't cost the others")


async def test_full_disk():
    print("a full disk")
    r = Router(Settings.from_env())
    r.alerts.add(time.time() - 1, "ring anyway")
    full = OSError(errno.ENOSPC, "No space left on device")
    with mock.patch("vesper.store.open", side_effect=full, create=True):
        a = await r.ask("add glue to my shopping list")
        check("disk is full" in a.reply and a.error, a.reply)
        check(await r.alerts.fire_due() == 1 and "ring anyway" in r.alerts.events[-1].text, "a due reminder still rings")
    check("milk" in Router(Settings.from_env()).lists.lists["shopping"], "the old file is untouched")


def test_backup():
    print("backup.sh")
    app, bin_ = HOME / "Vesper", HOME / "bin"
    app.mkdir()
    bin_.mkdir()
    (bin_ / "systemctl").write_text("#!/bin/sh\nexit 3\n")
    (bin_ / "systemctl").chmod(0o755)
    (app / "backup.sh").write_text((ROOT / "backup.sh").read_text())
    (app / ".env").write_text("VESPER_TOKEN=old-token\nVESPER_LOCAL_MODEL=x:4b\n")
    env = {"HOME": str(HOME), "PATH": f"{bin_}:{os.environ['PATH']}"}

    def run(*args):
        r = subprocess.run(["bash", str(app / "backup.sh"), *map(str, args)], env=env, capture_output=True, text=True)
        return r.returncode, r.stdout + r.stderr
    data = HOME / ".vesper"
    (data / "models").mkdir()
    (data / "models" / "big.onnx").write_text("x")
    code, out = run()
    made = list(HOME.glob("vesper-backup-*.tgz"))
    check(code == 0 and len(made) == 1, "writes one file")
    check(made[0].stat().st_mode & 0o077 == 0, "only you can read it")
    listing = subprocess.run(["tar", "tzf", str(made[0])], capture_output=True, text=True).stdout
    check("lists.json" in listing and "settings.env" in listing and "big.onnx" not in listing, "data and settings, no models")
    want = (data / "lists.json").read_bytes()
    (data / "lists.json").write_text('{"lists": {"shopping": ["other"]}}')
    (app / ".env").write_text("VESPER_TOKEN=new-token\n")
    bad = HOME / "bad.tgz"
    bad.write_bytes(made[0].read_bytes()[:200])
    code, out = run("--restore", bad)
    check(code == 1 and "Nothing was changed" in out and "new-token" in (app / ".env").read_text(), "a damaged backup changes nothing")
    check(run("--restore", HOME / "nope.tgz")[0] == 1, "a missing file is refused")
    code, out = run("--restore", made[0])
    check(code == 0 and (data / "lists.json").read_bytes() == want and "old-token" in (app / ".env").read_text(), "puts it all back")
    aside = list(data.glob("before-*/lists.json"))
    check(len(aside) == 1 and "other" in aside[0].read_text() and list(app.glob(".env.before-*")), "and keeps what was there")
    check("bash local.sh" in out, "says what a new card still needs")


if __name__ == "__main__":
    test_power_cut()
    asyncio.run(test_damage())
    asyncio.run(test_full_disk())
    test_backup()
    print(f"\nAll {PASS} checks passed.")
