"""Telegram wrapper: send messages, and read incoming updates (self-registration).

The bot token lives in the URL path (Telegram's API design), so every requests
exception -- and every raise_for_status() -- echoes it. No raw exception may
escape this module: _safe() strips the token and keeps the original type name
so logs stay diagnostic.
"""
import re

import requests

from bot.config import TELEGRAM_BOT_TOKEN

API_BASE = "https://api.telegram.org/bot{token}"

# Fallback net, deliberately loose: `bot` + anything-but-a-slash + `:` + rest.
# Catches a stale/rotated token still embedded in a cached URL, or a malformed
# one, neither of which the literal check in _safe() would know about.
_TOKEN_RE = re.compile(r"bot[^/\s]+:[A-Za-z0-9_\-]+")


class TelegramError(Exception):
    """A Telegram call failed. The message is guaranteed token-free."""


def _safe(exc: Exception) -> str:
    """Render an exception with our credential stripped out.

    Two layers with different failure modes: the literal replace is
    authoritative but only knows the token currently in .env; the regex is
    fuzzy but catches tokens we don't hold. Neither alone is sufficient.
    """
    msg = str(exc)
    # Guard the empty case -- "".replace() would insert the marker between
    # every character of the message.
    if TELEGRAM_BOT_TOKEN:
        msg = msg.replace(TELEGRAM_BOT_TOKEN, "<REDACTED>")
    msg = _TOKEN_RE.sub("bot<REDACTED>", msg)
    return f"{type(exc).__name__}: {msg}"


def send_message(text: str, chat_id: str) -> None:
    """Send `text` to the given Telegram chat id; raise TelegramError on failure."""
    url = API_BASE.format(token=TELEGRAM_BOT_TOKEN) + "/sendMessage"
    try:
        response = requests.post(url, data={"chat_id": chat_id, "text": text}, timeout=10)
        response.raise_for_status()
    except Exception as e:
        raise TelegramError(_safe(e)) from None


def get_updates(offset: int = 0) -> list[dict]:
    """Fetch incoming updates (messages) with update_id >= offset.

    Passing offset = last_update_id + 1 acknowledges everything before it, so the
    same message isn't processed twice. timeout=0 = short poll (don't long-poll in cron).
    """
    url = API_BASE.format(token=TELEGRAM_BOT_TOKEN) + "/getUpdates"
    try:
        response = requests.get(url, params={"offset": offset, "timeout": 0}, timeout=15)
        response.raise_for_status()
        return response.json().get("result", [])
    except Exception as e:
        raise TelegramError(_safe(e)) from None
