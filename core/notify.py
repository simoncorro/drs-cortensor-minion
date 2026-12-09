"""Telegram messages that can never take a daemon down."""
import json
import logging
import urllib.request

from .watchdog import Watchdog

TIMEOUT = 8
ALERT_DEADLINE = 10  # hard cap, DNS included
_WATCHDOG = Watchdog(max_abandoned=2)  # shared: a dead Telegram can strand 2 threads in total, not 1 per alert


def configured(settings):
    return bool(settings.telegram_bot_token and settings.telegram_chat_id)


def send_telegram(settings, text):
    body = json.dumps({"chat_id": settings.telegram_chat_id, "text": text}).encode()
    request = urllib.request.Request(f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage",
                                     data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=TIMEOUT):
        pass


def alert(settings, text, notify=send_telegram, log=None):
    """Send at most ALERT_DEADLINE seconds, swallow every failure. True only if it was delivered."""
    if not configured(settings):
        return False
    try:
        _WATCHDOG.run(lambda: notify(settings, text[:3500]), ALERT_DEADLINE)
        return True
    except Exception as err:  # type only: the text can contain the URL with the token
        (log or logging.getLogger("notify")).warning("Telegram failed: %s", type(err).__name__)
        return False
