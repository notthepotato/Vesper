"""Settings for VESPER, read from environment variables (and a .env file next to the project).

Every setting is VESPER_<NAME>. The old JARVIS_<NAME> spelling from phase 1 still works as a fallback,
so an existing Jarvis .env keeps working after the rename.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

_LINK = re.compile(r"^(?:https?|webcal)://", re.I)


def parse_calendars(raw: str) -> dict[str, str]:
    """'home=https://...ics,work=webcal://...'; a link without a name gets one. Links may contain = and commas."""
    out: dict[str, str] = {}
    for part in re.split(r",(?=\s*(?:[\w -]+=)?(?:https?|webcal)://)", raw):
        part = part.strip().rstrip(",")
        name, url = ("", part) if _LINK.match(part) else (part.partition("=")[0], part.partition("=")[2].strip())
        if _LINK.match(url):
            out[name.strip().lower() or f"calendar {len(out) + 1}"] = re.sub(r"^webcal://", "https://", url, flags=re.I)
    return out


PROJECT_DIR = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path) -> None:
    """Minimal .env loader. Values already in the environment win (systemd sets them first)."""
    if not path.is_file():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'" and not key.endswith("SENSOR_PASSWORD"):
            value = value[1:-1]
        os.environ.setdefault(key, value)


def _env(name: str, default: str = "") -> str:
    """VESPER_<name>, falling back to the phase-1 JARVIS_<name>."""
    for key in (f"VESPER_{name}", f"JARVIS_{name}"):
        val = os.environ.get(key)
        if val is not None and val.strip() != "":
            return val.strip()
    return default


def _bool(name: str, default: bool) -> bool:
    val = _env(name)
    if not val:
        return default
    return val.lower() in {"1", "true", "yes", "on"}


def _float(name: str) -> float | None:
    val = _env(name)
    return float(val) if val else None


def _choice(name: str, allowed: tuple[str, ...]) -> str:
    """One of `allowed`; anything else means the first one."""
    val = _env(name).lower()
    return val if val in allowed else allowed[0]


def _hours(raw: str, default: tuple[int, int]) -> tuple[int, int]:
    """'8-22' -> (8, 22)."""
    m = re.fullmatch(r"\s*(\d{1,2})\s*-\s*(\d{1,2})\s*", raw)
    return (int(m.group(1)) % 24, int(m.group(2))) if m and int(m.group(1)) <= 24 and int(m.group(2)) <= 24 else default


def _sensor(raw: str) -> str:
    raw = raw.strip().rstrip("/")
    return raw if not raw or raw.startswith(("http://", "https://")) else "http://" + raw


def _brain(mode: str, local_model: str) -> str:
    if mode in {"auto", "local", "claude"}:
        if mode != "claude" and not local_model:
            return "claude"  # nothing local to run
        return mode
    return "auto" if local_model else "claude"


def _printers(raw: str) -> dict[str, str]:
    """Parse 'trident=http://trident.local:7125,delta=http://deltaflyer.local:7125'."""
    printers: dict[str, str] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, url = part.split("=", 1)
        printers[name.strip().lower()] = url.strip().rstrip("/")
    return printers


@dataclass
class Settings:
    token: str
    host: str = "0.0.0.0"
    port: int = 8765

    name: str = "Vesper"
    user_name: str = ""
    call_me: str = ""
    timezone: str = "America/Los_Angeles"
    units: str = "imperial"  # or "metric"

    model: str = "haiku"
    effort: str = "low"
    max_turns: int = 10
    max_usd_per_request: float | None = 0.25
    session_timeout_min: float = 10.0
    web_search: bool = True

    home_lat: float | None = None
    home_lon: float | None = None
    home_label: str = "home"

    printers: dict[str, str] = field(default_factory=dict)
    moonraker_api_key: str = ""
    printer_alerts: bool = True  # tell you when a print finishes or fails
    mesh_alerts: str = "off"  # new mesh messages as alerts: "off", "dm" (only ones to you) or "all"

    calendars: dict[str, str] = field(default_factory=dict, repr=False)  # name -> secret .ics link, read-only
    calendar_alert_min: int = 15  # heads-up before an event; 0 = off

    # Push notifications through ntfy (https://ntfy.sh): reminders and printer alerts reach your phone.
    ntfy_url: str = ""  # e.g. https://ntfy.sh/vesper-<something-long-and-random>
    ntfy_token: str = ""

    # Which brain answers: "auto" (instant answers, then the local model, Claude only when needed),
    # "local" (never Claude), or "claude" (always Claude). Empty = auto if a local model is set, else claude.
    brain: str = "claude"
    local_model: str = ""
    ollama_url: str = "http://127.0.0.1:11434"
    local_timeout: float = 120.0
    local_keep_alive: str = "24h"
    local_ctx: int = 6144  # tokens the local model can see: VESPER's tools take about 2500

    # Talking on the deck itself (voice.sh sets this up)
    voice_on: bool = False
    wake_word: bool = False  # keep the microphone open and listen for "Hey <name>"
    speak_alerts: bool = True  # say reminders, calendar and printer alerts out loud
    voice: str = "en_GB-alan-medium"  # a Piper voice
    mic: str = ""  # ALSA device; empty = find one
    speaker: str = ""

    # Is anyone in the room? The CYD Human Detector, over your own Wi-Fi (room.sh sets this up)
    sensor_url: str = ""
    sensor_password: str = field(default="", repr=False)
    greet: bool = False  # say hello when someone comes back
    greet_hours: tuple[int, int] = (8, 22)  # no speaking up when someone walks in outside these

    pc_key: str = field(default="", repr=False)  # shared with VESPER PC on your computer; pc.sh makes it

    data_dir: Path = Path.home() / ".vesper"

    @property
    def models_dir(self) -> Path:
        return self.data_dir / "models"

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv(PROJECT_DIR / ".env")
        token = _env("TOKEN")
        if len(token) < 24:
            raise SystemExit(
                "VESPER_TOKEN is missing or too short (need 24+ characters). "
                "install.sh generates one in .env for you."
            )
        budget = _float("MAX_USD_PER_REQUEST")
        return cls(
            token=token,
            host=_env("HOST", "0.0.0.0"),
            port=int(_env("PORT", "8765")),
            name=_env("NAME", "Vesper"),
            user_name=_env("USER_NAME", ""),
            call_me=_env("CALL_ME"),
            timezone=_env("TIMEZONE", "America/Los_Angeles"),
            units=_env("UNITS", "imperial").lower(),
            model=_env("MODEL", "haiku"),
            effort=_env("EFFORT", "low"),
            max_turns=int(_env("MAX_TURNS", "10")),
            max_usd_per_request=budget if budget is not None else 0.25,
            session_timeout_min=float(_env("SESSION_TIMEOUT_MIN", "10")),
            web_search=_bool("WEB_SEARCH", True),
            home_lat=_float("HOME_LAT"),
            home_lon=_float("HOME_LON"),
            home_label=_env("HOME_LABEL", "home"),
            printers=_printers(_env("PRINTERS", "")),
            moonraker_api_key=_env("MOONRAKER_API_KEY", ""),
            printer_alerts=_bool("PRINTER_ALERTS", True),
            calendars=parse_calendars(_env("CALENDARS")),
            calendar_alert_min=int(_env("CALENDAR_ALERT_MIN", "15")),
            mesh_alerts=_choice("MESH_ALERTS", ("off", "dm", "all")),
            ntfy_url=_env("NTFY_URL").rstrip("/"),
            ntfy_token=_env("NTFY_TOKEN"),
            voice_on=_bool("VOICE", False),
            wake_word=_bool("WAKE_WORD", False),
            speak_alerts=_bool("SPEAK_ALERTS", True),
            voice=_env("VOICE_NAME", "en_GB-alan-medium"),
            mic=_env("MIC"),
            speaker=_env("SPEAKER"),
            sensor_url=_sensor(_env("SENSOR")),
            sensor_password=_env("SENSOR_PASSWORD"),
            greet=_bool("GREET", False),
            greet_hours=_hours(_env("GREET_HOURS"), (8, 22)),
            pc_key=_env("PC_KEY"),
            data_dir=Path(_env("DATA_DIR", str(Path.home() / ".vesper"))).expanduser(),
            brain=_brain(_env("BRAIN").lower(), _env("LOCAL_MODEL")),
            local_model=_env("LOCAL_MODEL"),
            ollama_url=_env("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/"),
            local_timeout=float(_env("LOCAL_TIMEOUT", "120")),
            local_ctx=max(2048, int(_env("LOCAL_CTX", "6144"))),
            local_keep_alive=_env("LOCAL_KEEP_ALIVE", "24h"),
        )
