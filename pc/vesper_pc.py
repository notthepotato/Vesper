#!/usr/bin/env python3
"""VESPER PC: lets VESPER on your cyberdeck control this computer.

    python3 vesper_pc.py                 the window (paste the pairing code from `bash pc.sh` on the deck)
    python3 vesper_pc.py --no-window     just connect, for a PC without a desktop
    python3 vesper_pc.py --pair CODE [--commands]    save the pairing code (and allow commands)

It talks to the deck and nothing else, and it opens no port: it asks the deck for something to do and checks that the
answer is signed with your pairing key. Python's standard library only. Windows and Linux.
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import difflib
import hashlib
import hmac
import html
import json
import os
import platform
import queue
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

VERSION = "1.1"
WINDOWS = os.name == "nt"
RUN_WAIT_S = 20
NONCE = 16
MAX_REPLY = 1_000_000
# straight to the deck, never through a proxy
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ---- settings ---------------------------------------------------------------------

def settings_file() -> Path:
    if os.environ.get("VESPER_PC_DIR"):
        base = Path(os.environ["VESPER_PC_DIR"])
    elif WINDOWS:
        base = Path(os.environ.get("APPDATA") or Path.home()) / "VESPER PC"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "vesper-pc"
    return base / "settings.json"


def load_settings() -> dict:
    out = {"urls": [], "key": "", "commands": False, "paused": False}
    try:
        got = json.loads(settings_file().read_text(encoding="utf-8"))
        out.update({k: got[k] for k in out if k in got and isinstance(got[k], type(out[k]))})
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return out


def save_settings(s: dict) -> None:
    path = settings_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(s, f)
    os.replace(tmp, path)


def read_code(code: str) -> tuple[list[str], str]:
    """The deck's addresses and the key from a pairing code. Raises ValueError."""
    code = "".join(code.split())
    if not code.startswith("VPC1."):
        raise ValueError("That isn't a pairing code. It starts with VPC1.")
    try:
        raw = code[5:]
        data = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        urls, key = data["u"], data["k"]
    except (ValueError, KeyError, TypeError):
        raise ValueError("Part of that code is missing. Copy the whole line.") from None
    if not (isinstance(key, str) and len(key) >= 32 and isinstance(urls, list) and urls
            and all(isinstance(u, str) and re.match(r"https?://", u) for u in urls)):
        raise ValueError("Part of that code is missing. Copy the whole line.")
    return urls, key


# ---- doing things -----------------------------------------------------------------

class Refused(Exception):
    """Something to say instead of doing it."""


def _quiet() -> dict:
    """No console window flashing up."""
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if WINDOWS else {}


def _own_env() -> dict:
    """The environment without what a packaged app adds for itself, which breaks other programs."""
    env = dict(os.environ)
    if getattr(sys, "frozen", False):
        for name in [n for n in env if n.startswith(("_PYI", "_MEI"))]:
            del env[name]
        if "LD_LIBRARY_PATH_ORIG" in env:
            env["LD_LIBRARY_PATH"] = env.pop("LD_LIBRARY_PATH_ORIG")
    return env


def system(*path: str) -> str:
    """Windows' own copy of a program. By name alone, one planted next to this app would win."""
    windows = Path(os.environ.get("SystemRoot") or r"C:\Windows")
    return str(windows / path[0]) if path[0] == "explorer.exe" else str(windows.joinpath("System32", *path))


def powershell(script: str) -> list[str]:
    script = "$ProgressPreference='SilentlyContinue'; [Console]::OutputEncoding=[Text.Encoding]::UTF8; " + script
    return [system("WindowsPowerShell", "v1.0", "powershell.exe"), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand",
            base64.b64encode(script.encode("utf-16-le")).decode()]


def output(cmd: list[str], timeout: float = 8, **env: str) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL,
                           env={**_own_env(), **env}, **_quiet())
    except FileNotFoundError:
        raise Refused(f"This PC doesn't have {Path(cmd[0]).name}, which that needs.") from None
    except subprocess.TimeoutExpired:
        raise Refused("That took too long, so I gave up on it.") from None
    if r.returncode:
        raise Refused("Your PC said no to that.")
    return r.stdout.decode("utf-8", "replace")


def _words(s: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", s.lower()))


def best_match(wanted: str, names: list[str]) -> str | None:
    """The app it almost certainly means: the same words, then the start of a name, then a near miss."""
    want = _words(wanted)
    if not want:
        return None
    by = {}
    for n in sorted(names, key=len):
        by.setdefault(_words(n), n)
    if want in by:
        return by[want]
    squashed = want.replace(" ", "")
    for n in by:
        if n.replace(" ", "") == squashed:
            return by[n]
    skip = re.compile(r"\b(?:uninstall|remove|readme|release notes|help|website|documentation)\b")
    hits = [n for n in by if re.search(rf"\b{re.escape(want)}\b", n) and not skip.search(n)]
    if hits:
        return by[min(hits, key=lambda n: (not n.startswith(want), len(n)))]
    near = difflib.get_close_matches(want, by, 1, 0.8)
    return by[near[0]] if near else None


_apps: tuple[float, dict[str, str]] = (0.0, {})


def apps() -> dict[str, str]:
    """Name -> how to start it: everything in the Start menu, or the .desktop files on Linux."""
    global _apps
    if _apps[1] and time.monotonic() - _apps[0] < 300:
        return _apps[1]
    found: dict[str, str] = {}
    if WINDOWS:
        rows = json.loads(output(powershell("ConvertTo-Json -Compress @(Get-StartApps | Select-Object Name,AppID)"), 9) or "[]")
        for row in rows if isinstance(rows, list) else [rows]:
            found.setdefault(row["Name"], row["AppID"])
    else:
        dirs = [os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local/share"),
                *(os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":"),
                "/var/lib/flatpak/exports/share", "/var/lib/snapd/desktop"]
        for d in dirs:
            for f in sorted(Path(d, "applications").glob("*.desktop")):
                try:
                    text = f.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                name = re.search(r"^Name=(.+)$", text, re.M)
                if name and not re.search(r"^(?:NoDisplay|Hidden)=true", text, re.M | re.I):
                    found.setdefault(name.group(1).strip(), str(f))
    _apps = (time.monotonic(), found)
    return found


SITES = {"youtube": "youtube.com", "google": "google.com", "gmail": "mail.google.com", "github": "github.com",
         "reddit": "reddit.com", "netflix": "netflix.com", "twitch": "twitch.tv", "wikipedia": "wikipedia.org"}


def do_open(what: str) -> str:
    address = SITES.get(_words(what), what if re.fullmatch(r"(?:https?://)?(?:[\w-]+\.)+[a-z]{2,}(?::\d+)?(?:/\S*)?", what, re.I) else "")
    name = None if address == what else best_match(what, list(apps()))
    if name:
        app = apps()[name]
        if WINDOWS:
            subprocess.Popen([system("explorer.exe"), f"shell:AppsFolder\\{app}"], env=_own_env(), **_quiet())
        else:
            launcher = ["gio", "launch", app] if shutil.which("gio") else ["gtk-launch", Path(app).stem]
            if not shutil.which(launcher[0]):
                raise Refused("This PC has no gio or gtk-launch, so I can't open apps on it.")
            subprocess.Popen(launcher, env=_own_env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
        return f"Opening {name}."
    if address:
        webbrowser.open(address if "://" in address else "https://" + address)
        return f"Opening {address}."
    raise Refused(f"I can't find an app called {what} on your PC.")


# Asks each window to close, as if you'd clicked its X, so the app can still say "save changes?"
_CLOSE = """
$w = $env:VESPER_TARGET
$all = Get-Process | Where-Object { $_.MainWindowHandle -ne 0 -and $_.Id -ne $PID }
$hit = $all | Where-Object { $_.ProcessName -eq $w -or $_.Description -eq $w }
if (-not $hit) { $e = [regex]::Escape($w); $hit = $all | Where-Object { $_.Description -match "\\b$e\\b" -or $_.MainWindowTitle -match "(^|[-\u2013\u2014|] )$e$" } }
$hit | ForEach-Object { $null = $_.CloseMainWindow(); $_.ProcessName }
"""


def do_close(what: str) -> str:
    if WINDOWS:
        if not output(powershell(_CLOSE), VESPER_TARGET=what).strip():
            raise Refused(f"{what} doesn't have a window open.")
        return f"I asked {what} to close. If it has unsaved work, it's waiting for you to answer."
    name = _words(what).replace(" ", "-")
    for candidate in (name, name.replace("-", ""), name.split("-")[-1]):
        if candidate and subprocess.run(["pkill", "-TERM", "-i", "-x", "-u", str(os.getuid()), "--", candidate]).returncode == 0:
            return f"I asked {what} to close."
    raise Refused(f"{what} isn't running.")


def _press(key: int, times: int = 1) -> None:
    for _ in range(times):
        ctypes.windll.user32.keybd_event(key, 0, 0, 0)
        ctypes.windll.user32.keybd_event(key, 0, 2, 0)


def do_volume(how: str) -> str:
    if WINDOWS:
        if how == "mute":
            _press(0xAD)
        elif how in ("up", "down"):
            _press(0xAF if how == "up" else 0xAE, 5)        # 2% a press
        else:
            _press(0xAE, 50)
            _press(0xAF, round(int(how) / 2))
    else:
        level = {"mute": None, "up": "+10%", "down": "-10%"}.get(how, f"{how}%")
        output(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "toggle"] if level is None
               else ["pactl", "set-sink-volume", "@DEFAULT_SINK@", level])
    return {"mute": "Mute switched.", "up": "Turned it up.", "down": "Turned it down."}.get(how, f"Volume at {how} percent.")


def do_media(what: str) -> str:
    if WINDOWS:
        _press({"play": 0xB3, "next": 0xB0, "previous": 0xB1}[what])
    else:
        output(["playerctl", {"play": "play-pause"}.get(what, what)])
    return {"play": "Pressed play/pause.", "next": "Next one.", "previous": "Previous one."}[what]


def do_status() -> str:
    disk = shutil.disk_usage(os.environ.get("SystemDrive", "C:") + "\\" if WINDOWS else "/")
    if WINDOWS:
        class Memory(ctypes.Structure):
            _fields_ = [("size", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [(f"f{i}", ctypes.c_ulonglong) for i in range(7)]
        m = Memory()
        m.size = ctypes.sizeof(m)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
        used = m.load
        ticks = ctypes.windll.kernel32.GetTickCount64
        ticks.restype = ctypes.c_ulonglong
        up = ticks() / 1000
    else:
        info = dict(re.findall(r"^(\w+):\s+(\d+)", Path("/proc/meminfo").read_text(), re.M))
        used = round(100 - 100 * int(info["MemAvailable"]) / int(info["MemTotal"]))
        up = float(Path("/proc/uptime").read_text().split()[0])
    hours = int(up // 3600)
    on = f"{hours // 24} days" if hours >= 48 else f"{hours} hours" if hours > 1 else f"{int(up // 60)} minutes"
    return f"Your PC is on. Memory is {used}% full, {disk.free // 10**9} GB of disk is free, and it's been up for {on}."


def do_run(command: str) -> tuple[bool, str, str]:
    """Runs it as you, waits a while, and never kills it: a long one is left to finish."""
    out = tempfile.TemporaryFile()
    if WINDOWS:
        # what a command returns to PowerShell isn't its exit code unless we pass it on
        cmd = powershell("$global:LASTEXITCODE=0; " + command + "\nif (-not $?) { if ($LASTEXITCODE) { exit $LASTEXITCODE } exit 1 }; exit $LASTEXITCODE")
        more = _quiet()
    else:
        cmd, more = [shutil.which("bash") or "sh", "-c", command], {"start_new_session": True}
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, cwd=Path.home(), env=_own_env(), **more)
    try:
        code = p.wait(RUN_WAIT_S)
    except subprocess.TimeoutExpired:
        return True, "It's still running, so I'm leaving it to finish.", ""
    out.seek(0)
    text = out.read(20_000).decode("utf-8", "replace").strip()
    out.close()
    printed, xml, errors = text.partition("#< CLIXML")
    if xml:         # how PowerShell writes errors down a pipe
        errors = "".join(re.findall(r'<S S="Error">(.*?)</S>', errors, re.S)).replace("_x000D__x000A_", "\n")
        text = (printed + html.unescape(errors)).strip()
    if code:
        return False, f"It ran, but reported an error (code {code}).", text
    return True, "Done. It said:" if text else "Done.", text


def later(cmd) -> None:
    """After a moment, so the deck hears it worked before the PC goes away."""
    def go():
        try:
            cmd()
        except Refused:
            pass
    t = threading.Timer(2, go)
    t.daemon = True
    t.start()


def do_lock() -> str:
    if WINDOWS:
        if not ctypes.windll.user32.LockWorkStation():
            raise Refused("Windows wouldn't lock the screen.")
    else:
        output(["loginctl", "lock-session"])
    return "Locked."


def do_sleep() -> str:
    later(lambda: output(powershell("Add-Type -AssemblyName System.Windows.Forms; "
                                    "$null=[System.Windows.Forms.Application]::SetSuspendState('Suspend',$false,$false)")
                         if WINDOWS else ["systemctl", "suspend"], 60))
    return "Putting it to sleep."


def do_shutdown(restart: bool = False) -> str:
    if WINDOWS:
        output([system("shutdown.exe"), "/r" if restart else "/s", "/t", "30"])
    else:
        output(["shutdown", "-r" if restart else "-h", "+1"])
    return ("Restarting" if restart else "Shutting down") + (" in 30 seconds." if WINDOWS else " in a minute.") + " Say \"cancel the shutdown\" to stop it."


def do_abort() -> str:
    output([system("shutdown.exe"), "/a"] if WINDOWS else ["shutdown", "-c"])
    return "Cancelled. Your PC stays on."


def act(job: dict, s: dict) -> dict:
    """Does one job from the deck. The settings here have the last word, whatever the deck says."""
    action, target = str(job.get("action")), str(job.get("target") or "")
    ok, say, out = True, "", ""
    try:
        if s["paused"]:
            raise Refused("PC control is paused on your PC.")
        if action == "run":
            if not s["commands"]:
                raise Refused("Commands are switched off on your PC.")
            ok, say, out = do_run(target)
        elif action == "volume" and re.fullmatch(r"up|down|mute|\d{1,2}|100", target):
            say = do_volume(target)
        elif action == "media" and target in ("play", "next", "previous"):
            say = do_media(target)
        elif action in ("open", "close") and target:
            say = {"open": do_open, "close": do_close}[action](target)
        elif action in ("lock", "sleep", "shutdown", "restart", "abort", "status"):
            say = {"lock": do_lock, "sleep": do_sleep, "shutdown": do_shutdown, "abort": do_abort, "status": do_status,
                   "restart": lambda: do_shutdown(True)}[action]()
        else:
            raise Refused("The app on your PC doesn't know how to do that. It may need updating.")
    except Refused as e:
        ok, say = False, str(e)
    except Exception as e:      # one bad job mustn't end the connection
        ok, say = False, f"Your PC couldn't do that ({type(e).__name__})."
    return {"id": job.get("id"), "ok": ok, "say": say, "out": out}


# ---- the connection ---------------------------------------------------------------

def sign(key: str, *parts: bytes) -> str:
    return hmac.new(key.encode(), b"\n".join(parts), hashlib.sha256).hexdigest()


def scramble(key: str, label: bytes, nonce: bytes, data: bytes) -> bytes:
    """Encrypts or decrypts: a keystream of HMAC-SHA256(nonce, counter) under a key of its own, used once per nonce."""
    own = hmac.new(key.encode(), b"encrypt " + label, hashlib.sha256).digest()
    stream = b"".join(hmac.new(own, nonce + i.to_bytes(4, "big"), hashlib.sha256).digest() for i in range(len(data) // 32 + 1))
    return bytes(a ^ b for a, b in zip(data, stream))


class Link(threading.Thread):
    """Asks the deck for something to do, over and over. `tell` gets (kind, text) for the window or the terminal."""

    def __init__(self, settings: dict, tell):
        super().__init__(daemon=True)
        self.s = settings
        self.tell = tell
        self.stop = threading.Event()
        self.last = ""
        self.token = ""         # from the deck's last answer: proves this isn't a recording

    def _state(self, text: str) -> None:
        if text != self.last:
            self.last = text
            self.tell("state", text)

    def ask(self, url: str, results: list[dict]) -> dict:
        nonce = secrets.token_bytes(NONCE)
        body = json.dumps({"token": self.token, "name": platform.node() or "PC", "system": "Windows" if WINDOWS else "Linux",
                           "commands": self.s["commands"], "paused": self.s["paused"], "results": results}).encode()
        body = nonce + scramble(self.s["key"], b"pc", nonce, body)
        req = urllib.request.Request(url.rstrip("/") + "/pc", body, {
            "Content-Type": "application/octet-stream", "X-Vesper-Sign": sign(self.s["key"], b"pc", body)})
        with HTTP.open(req, timeout=15) as r:
            raw = r.read(MAX_REPLY)
            if not hmac.compare_digest(sign(self.s["key"], b"deck", nonce, raw), r.headers.get("X-Vesper-Sign", "")):
                raise PermissionError
        out = json.loads(scramble(self.s["key"], b"deck", raw[:NONCE], raw[NONCE:]))
        self.token = out["next"]
        return out

    def run(self) -> None:
        results: list[dict] = []
        wait, i = 1.0, 0
        while not self.stop.is_set():
            urls = self.s["urls"]
            if not urls or not self.s["key"]:
                self._state("Not paired yet")
                self.stop.wait(1)
                continue
            try:
                answer = self.ask(urls[i % len(urls)], results)
            except urllib.error.HTTPError as e:
                self._state({403: "The deck doesn't accept this pairing code. Run pc.sh on it for the right one, and update both VESPERs.",
                             404: "The deck isn't set up for PC control. Run pc.sh on it."}
                            .get(e.code, f"The deck answered with an error ({e.code})"))
                self.stop.wait(10)
                continue
            except PermissionError:
                self._state("Something answered that isn't your deck, so I ignored it")
                i += 1
                self.stop.wait(5)
                continue
            except Exception:       # offline, asleep, wrong network: keep trying each address
                i += 1
                if i % len(urls) == 0:
                    self._state("Can't reach the deck. Still trying.")
                    self.stop.wait(wait)
                    wait = min(wait * 1.5, 15)
                continue
            wait = 1.0
            if not answer["took"]:      # the first one, or the deck restarted: say it again with the token it just gave
                self.stop.wait(.1)
                continue
            results = []
            self._state("Paused: connected, but not doing anything" if self.s["paused"] else "Connected to VESPER")
            for job in answer["do"]:
                r = act(job, self.s)
                self.tell("log", f"{job.get('action')} {job.get('target') or ''}".strip() + f": {r['say']}")
                results.append(r)


# ---- starting with the computer ---------------------------------------------------

def _start_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--background"]
    python = Path(sys.executable)
    if WINDOWS and python.with_name("pythonw.exe").exists():
        python = python.with_name("pythonw.exe")
    return [str(python), str(Path(__file__).resolve()), "--background"]


def _autostart_file() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "autostart" / "vesper-pc.desktop"


def starts_with_pc() -> bool:
    if not WINDOWS:
        return _autostart_file().exists()
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as k:
            winreg.QueryValueEx(k, "VESPER PC")
        return True
    except OSError:
        return False


def set_start_with_pc(on: bool) -> None:
    command = _start_command()
    if WINDOWS:
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as k:
            if on:
                winreg.SetValueEx(k, "VESPER PC", 0, winreg.REG_SZ, subprocess.list2cmdline(command))
            elif starts_with_pc():
                winreg.DeleteValue(k, "VESPER PC")
        return
    f = _autostart_file()
    if on:
        f.parent.mkdir(parents=True, exist_ok=True)
        quoted = " ".join('"' + re.sub(r'(["`$\\])', r"\\\1", c).replace("%", "%%") + '"' for c in command)
        f.write_text(f"[Desktop Entry]\nType=Application\nName=VESPER PC\nExec={quoted}\n", encoding="utf-8")
    else:
        f.unlink(missing_ok=True)


# ---- the window -------------------------------------------------------------------

def only_copy():
    """Holds a lock while it runs, so two copies don't fight over the connection. None if there's one already."""
    path = settings_file().with_name("running")
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+")
    try:
        if WINDOWS:
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def window(background: bool) -> None:
    import tkinter as tk
    from tkinter import messagebox

    s = load_settings()
    news: queue.Queue = queue.Queue()
    link = Link(s, lambda kind, text: news.put((kind, text)))
    root = tk.Tk()
    root.title("VESPER PC")
    bg, fg, dim, accent = "#0b0f14", "#d8e2ec", "#8494a5", "#4fd1c5"
    root.configure(bg=bg, padx=18, pady=14)
    root.minsize(460, 420)
    font = ("Segoe UI" if WINDOWS else "TkDefaultFont", 10)

    def label(text="", color=fg, size=10, **kw):
        w = tk.Label(root, text=text, bg=bg, fg=color, font=(font[0], size), anchor="w", justify="left", wraplength=420, **kw)
        w.pack(fill="x", pady=(0, 6))
        return w

    def save():
        try:
            save_settings(s)
        except OSError:
            messagebox.showerror("VESPER PC", "Couldn't save the settings: check that the disk isn't full.")

    def button(parent, text, command):
        return tk.Button(parent, text=text, command=command, bg="#1b2530", fg=fg, activebackground="#263443",
                         activeforeground=fg, relief="flat", padx=12, pady=5, font=font)

    label("VESPER PC", accent, 15)
    state = label("Starting...", fg, 11)
    label("Pairing code: run  bash ~/Vesper/pc.sh  on the deck and paste the line it gives you.", dim)
    row = tk.Frame(root, bg=bg)
    row.pack(fill="x", pady=(0, 10))
    entry = tk.Entry(row, bg="#141b23", fg=fg, insertbackground=fg, relief="flat", font=font, show="•")
    entry.pack(side="left", fill="x", expand=True, ipady=5, padx=(0, 8))

    def pair():
        try:
            urls, key = read_code(entry.get())
        except ValueError as e:
            messagebox.showwarning("VESPER PC", str(e))
            return
        s["urls"], s["key"] = urls, key
        entry.delete(0, "end")
        state.config(text="Paired. Connecting...")
        link.last = ""
        save()

    button(row, "Pair", pair).pack(side="left")
    entry.bind("<Return>", lambda e: pair())

    def tick(text, value, changed):
        var = tk.BooleanVar(value=value)
        tk.Checkbutton(root, text=text, variable=var, command=lambda: changed(var), bg=bg, fg=fg, selectcolor="#141b23",
                       activebackground=bg, activeforeground=fg, anchor="w", font=font, highlightthickness=0).pack(fill="x")

    def commands(var):
        if var.get() and not messagebox.askyesno("VESPER PC", "With this on, VESPER can run any command on this PC as you. It shows you "
                                                 "each one and waits for your yes.\n\nAllow commands?"):
            var.set(False)
        s["commands"] = var.get()
        save()

    def paused(var):
        s["paused"] = var.get()
        save()

    def start(var):
        try:
            set_start_with_pc(var.get())
        except OSError:
            var.set(not var.get())
            messagebox.showerror("VESPER PC", "Couldn't change that setting.")

    tick("Allow commands (VESPER asks you before each one)", s["commands"], commands)
    tick("Pause: do nothing until I untick this", s["paused"], paused)
    tick("Start when I log in", starts_with_pc(), start)
    label("", size=4)
    label("What VESPER did", dim)
    log = tk.Text(root, height=8, bg="#141b23", fg=fg, relief="flat", font=font, state="disabled", wrap="word", padx=8, pady=6)
    log.pack(fill="both", expand=True)
    label("Close this window to disconnect. Minimize it to keep going.", dim).pack(pady=(8, 0))

    def pump():
        while not news.empty():
            kind, text = news.get()
            if kind == "state":
                state.config(text=text)
            else:
                log.config(state="normal")
                log.insert("end", time.strftime("%H:%M  ") + text + "\n")
                log.delete("1.0", "end-300l")
                log.see("end")
                log.config(state="disabled")
        root.after(200, pump)

    link.start()
    pump()
    if background and s["key"]:
        root.iconify()
    if os.environ.get("VESPER_PC_SELFTEST"):        # the build checks that the window opens
        root.after(1500, root.destroy)
    root.mainloop()
    link.stop.set()


def main() -> int:
    p = argparse.ArgumentParser(description="Lets VESPER on your cyberdeck control this computer.")
    p.add_argument("--pair", metavar="CODE", help="save the pairing code from pc.sh")
    p.add_argument("--commands", action="store_true", help="with --pair: allow commands (VESPER asks before each one)")
    p.add_argument("--no-window", action="store_true", help="connect without a window")
    p.add_argument("--background", action="store_true", help="start minimized")
    p.add_argument("--version", action="version", version=VERSION)
    a = p.parse_args()
    if a.pair:
        s = load_settings()
        try:
            s["urls"], s["key"] = read_code(a.pair)
        except ValueError as e:
            print(e)
            return 1
        s["commands"] = a.commands
        save_settings(s)
        print("Paired. Commands are " + ("allowed." if a.commands else "off."))
        return 0
    lock = only_copy()
    if lock is None:
        print("VESPER PC is already running.")
        return 0
    if a.no_window:
        link = Link(load_settings(), lambda kind, text: print(text, flush=True))
        link.start()
        try:
            while link.is_alive():
                link.join(1)
        except KeyboardInterrupt:
            link.stop.set()
        return 0
    try:
        window(a.background)
    except ImportError:
        print("The window needs tkinter (sudo apt install python3-tk). Or use --no-window.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
