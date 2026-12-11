"""One-way Telegram alerts (same bot/chat as AI Trading Agent, if you point it there).

Credentials: only the TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID environment variables (set with
setx); no file is read. The token and chat id are never printed or logged. Sending never raises: send() returns (ok, status).
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime
from typing import Callable

API = "https://api.telegram.org/bot{token}/sendMessage"
MAX_CHARS = 3900                      # Telegram allows 4096; room for the header
LONG_DIGITS = re.compile(r"\b\d{8,}\b")
UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)


def load_credentials() -> tuple[str, str] | None:
    """TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID from the environment, nothing else."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat = os.environ.get("TELEGRAM_CHAT_ID", "")
    return (token, chat) if token and chat else None


def clean(text: str) -> str:
    text = UUID.sub("[id]", text)
    return LONG_DIGITS.sub("[number removed]", text)


def chunks(body: str, size: int = MAX_CHARS) -> list[str]:
    parts, cur = [], ""
    for line in body.splitlines(keepends=True):
        while len(line) > size:
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(line[:size])
            line = line[size:]
        if len(cur) + len(line) > size:
            parts.append(cur)
            cur = ""
        cur += line
    if cur.strip():
        parts.append(cur)
    return parts or ["(empty)"]


class Telegram:
    def __init__(self, creds: tuple[str, str] | None, *, urlopen: Callable = urllib.request.urlopen,
                 sleep: Callable[[float], None] = time.sleep, title: str = "Vest bot"):
        self._creds, self.urlopen, self.sleep, self.title = creds, urlopen, sleep, title

    @property
    def configured(self) -> bool:
        return self._creds is not None

    def _post(self, text: str, silent: bool) -> None:
        token, chat = self._creds
        body = json.dumps({"chat_id": chat, "text": text, "disable_notification": silent,
                           "link_preview_options": {"is_disabled": True}}).encode("utf-8")
        req = urllib.request.Request(API.format(token=token), data=body,
                                     headers={"Content-Type": "application/json"})
        for attempt in (1, 2):
            try:
                with self.urlopen(req, timeout=10) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                if not data.get("ok"):
                    raise RuntimeError(data.get("description") or "Telegram returned ok=false")
                return
            except urllib.error.HTTPError as e:
                if e.code < 500 or attempt == 2:
                    raise RuntimeError(f"HTTP {e.code}") from None
            except (urllib.error.URLError, TimeoutError, OSError):
                if attempt == 2:
                    raise
            self.sleep(2)

    def send(self, text: str, *, urgent: bool, sound: bool | None = None) -> tuple[bool, str]:
        if not self._creds:
            return False, "Telegram isn't set up"
        token = self._creds[0]
        try:
            head = ("🚨 " if urgent else "") + f"{self.title} · {datetime.now():%a %b %d %H:%M}"
            parts = chunks(clean(text))
            for i, p in enumerate(parts, 1):
                n = f" ({i}/{len(parts)})" if len(parts) > 1 else ""
                self._post(f"{head}{n}\n\n{p.strip()}", silent=not (urgent if sound is None else sound))
            return True, f"sent ({len(parts)} message{'s' if len(parts) > 1 else ''})"
        except Exception as e:
            detail = f"{type(e).__name__}: {e}".replace(token, "<token>").replace(self._creds[1], "<chat>")
            return False, f"Telegram send failed ({detail})"
