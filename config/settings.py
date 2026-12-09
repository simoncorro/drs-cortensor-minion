"""Load and validate configuration. Anything missing or invalid aborts at startup."""
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

try:
    from dotenv import dotenv_values
except ImportError as err:  # pragma: no cover
    raise SystemExit("Missing dependency: run  python -m pip install python-dotenv") from err

ROOT = Path(__file__).resolve().parent.parent
REQUIRED = ("API_KEY", "SUBMIT_URL", "MARKETS_URL", "SOURCE_URLS")
# name: (type, default, smallest accepted value)
NUMBERS = {"MIN_IMPACT": (float, "0.20", 0), "MAX_PER_HOUR": (int, "5", 1),
           "MAX_PER_MARKET": (int, "3", 1), "POLL_SECONDS": (int, "60", 5),
           "CYCLE_TIMEOUT_SECONDS": (int, "45", 5), "TELEGRAM_HEARTBEAT_MINUTES": (int, "120", 0)}


class ConfigError(SystemExit):
    """SystemExit, so an unhandled one prints only the message."""


@dataclass(frozen=True)
class Settings:
    root: Path
    api_key: str = field(repr=False)
    submit_url: str
    markets_url: str
    source_urls: tuple
    min_impact: float
    max_per_hour: int
    max_per_market: int
    poll_seconds: int
    cycle_timeout_seconds: int = 45
    telegram_heartbeat_minutes: int = 120
    telegram_bot_token: str = field(default="", repr=False)
    telegram_chat_id: str = ""


def load_settings(root=ROOT, environ=None):
    root = Path(root)
    values = {k: (v or "").strip() for k, v in dotenv_values(root / ".env", encoding="utf-8-sig").items()}
    for name, value in (os.environ if environ is None else environ).items():
        if value.strip():
            values[name] = value.strip()

    problems = [f"{name} is missing" for name in REQUIRED if not values.get(name)]
    problems += [f"{name} still has the example value" for name in REQUIRED if "change-me" in values.get(name, "")]

    sources = tuple(u.strip() for u in values.get("SOURCE_URLS", "").split(",") if u.strip())
    urls = [("SUBMIT_URL", values.get("SUBMIT_URL")), ("MARKETS_URL", values.get("MARKETS_URL"))]
    for name, url in urls + [("SOURCE_URLS", u) for u in sources]:
        if url and (urlsplit(url).scheme != "https" or not urlsplit(url).hostname):
            problems.append(f"{name} must be an https URL")

    numbers = {}
    for name, (kind, default, smallest) in NUMBERS.items():
        try:
            number = kind(values.get(name) or default)
            if not math.isfinite(number) or number < smallest:
                raise ValueError
            numbers[name.lower()] = number
        except ValueError:
            problems.append(f"{name} must be a number >= {smallest}")

    token, chat = values.get("TELEGRAM_BOT_TOKEN", ""), values.get("TELEGRAM_CHAT_ID", "")
    if bool(token) != bool(chat):
        problems.append("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set together, or both left empty")

    if problems:
        raise ConfigError("Configuration error (see .env.example):\n  - " + "\n  - ".join(problems))
    return Settings(root=root, api_key=values["API_KEY"], submit_url=values["SUBMIT_URL"],
                    markets_url=values["MARKETS_URL"], source_urls=sources,
                    telegram_bot_token=token, telegram_chat_id=chat, **numbers)
