"""How the deck itself is doing: temperature, load, memory, disk, uptime, network and power warnings.
Read-only, from /proc, /sys and a few fixed commands with short timeouts."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess

THROTTLE_BITS = {
    0: "under-voltage right now", 1: "CPU frequency capped right now", 2: "throttled right now",
    3: "at the temperature limit right now", 16: "under-voltage since boot", 18: "throttled since boot",
}


def _read(path: str) -> str:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def _run(cmd: list[str]) -> str:
    if not shutil.which(cmd[0]):
        return ""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _uptime(seconds: float) -> str:
    d, rem = divmod(int(seconds), 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return f"{d} d {h} h"
    if h:
        return f"{h} h {m} min"
    return f"{m} min"


def _primary_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # no packet is sent; this just picks the outgoing interface
            return s.getsockname()[0]
    except OSError:
        return ""


def deck_status(units: str = "imperial") -> str:
    parts: list[str] = []

    raw = _read("/sys/class/thermal/thermal_zone0/temp")
    if raw.lstrip("-").isdigit():
        c = int(raw) / 1000
        parts.append(f"CPU {round(c)}°C" if units == "metric" else f"CPU {round(c)}°C ({round(c * 9 / 5 + 32)}°F)")

    try:
        load1, _, _ = os.getloadavg()
        parts.append(f"load {load1:.2f} on {os.cpu_count() or 1} cores")
    except OSError:
        pass

    mem = {}
    for line in _read("/proc/meminfo").splitlines():
        key, _, val = line.partition(":")
        if val.strip().split():
            mem[key] = int(val.strip().split()[0])
    if mem.get("MemTotal"):
        used = 1 - mem.get("MemAvailable", 0) / mem["MemTotal"]
        parts.append(f"memory {round(used * 100)}% used of {mem['MemTotal'] / 1048576:.1f} GB")

    try:
        du = shutil.disk_usage("/")
        parts.append(f"disk {du.free / 1e9:.1f} GB free of {du.total / 1e9:.0f} GB")
    except OSError:
        pass

    up = _read("/proc/uptime").split()
    if up:
        parts.append(f"up {_uptime(float(up[0]))}")

    net = []
    ssid = _run(["iwgetid", "-r"])
    if ssid:
        net.append(f"Wi-Fi {ssid}")
    ip = _primary_ip()
    if ip:
        net.append(f"IP {ip}")
    ts = _run(["tailscale", "ip", "-4"]).splitlines()
    if ts:
        net.append(f"Tailscale {ts[0]}")
    parts.append(", ".join(net) if net else "no network")

    thr = _run(["vcgencmd", "get_throttled"])  # Raspberry Pi only: throttled=0x50005
    if thr.startswith("throttled="):
        try:
            bits = int(thr.split("=", 1)[1], 16)
            flags = [msg for bit, msg in THROTTLE_BITS.items() if bits & (1 << bit)]
            parts.append("power: " + ("; ".join(flags) if flags else "OK, no under-voltage or throttling"))
        except ValueError:
            pass

    return "Deck: " + "; ".join(parts) + "."
