"""Telegram sender with a fake urlopen: no network."""
import io
import json
import urllib.error

from vestbot.telegram import Telegram, chunks, clean, load_credentials

TOKEN, CHAT = "123456:SECRET-token", "987654"


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def fake(results):
    calls = []

    def urlopen(req, timeout=10):
        calls.append(json.loads(req.data.decode()))
        r = results.pop(0)
        if isinstance(r, Exception):
            raise r
        return Resp(json.dumps(r).encode())
    return urlopen, calls


def test_urgent_has_sound_routine_is_silent():
    urlopen, calls = fake([{"ok": True}, {"ok": True}])
    tg = Telegram((TOKEN, CHAT), urlopen=urlopen, sleep=lambda s: None)
    assert tg.send("ACTION NEEDED: close Account 74", urgent=True)[0]
    assert tg.send("Opened funded pair", urgent=False)[0]
    assert calls[0]["disable_notification"] is False and calls[1]["disable_notification"] is True
    assert calls[0]["chat_id"] == CHAT and "close Account 74" in calls[0]["text"]


def test_retry_once_then_report_without_leaking_token():
    urlopen, calls = fake([urllib.error.URLError("down"), {"ok": True}])
    assert Telegram((TOKEN, CHAT), urlopen=urlopen, sleep=lambda s: None).send("x", urgent=True)[0]
    assert len(calls) == 2
    urlopen, _ = fake([urllib.error.URLError(f"bad {TOKEN} {CHAT}")] * 2)
    ok, status = Telegram((TOKEN, CHAT), urlopen=urlopen, sleep=lambda s: None).send("x", urgent=True)
    assert not ok and TOKEN not in status and CHAT not in status


def test_not_configured_never_raises():
    assert Telegram(None).send("x", urgent=True) == (False, "Telegram isn't set up")


def test_masking_and_splitting():
    assert "[number removed]" in clean("account 123456789")
    assert "[id]" in clean("44444444-4444-5444-8444-444444444444 has a position")
    assert "27,508.50" in clean("long @ 27,508.50")
    parts = chunks("line\n" * 2000, size=100)
    assert len(parts) > 1 and all(len(p) <= 100 for p in parts)


def test_credentials_come_only_from_env(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    assert load_credentials() is None
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "env-token")
    assert load_credentials() is None                        # both are needed
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "env-chat")
    assert load_credentials() == ("env-token", "env-chat")


def test_never_opens_a_telegram_json():
    import inspect
    import vestbot.config as c
    import vestbot.telegram as t
    import re
    src = inspect.getsource(t)
    assert "telegram.json" not in src and not re.search(r"(?<![\w.])open\(", src)
    assert not hasattr(c.Config(), "telegram_config_path")
