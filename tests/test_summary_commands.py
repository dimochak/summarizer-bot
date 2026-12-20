"""/summary_now і /summary_last_day: за який день підсумок.

Щоденний пост виходить о 23:59 і радить повний підсумок. /summary_now після
півночі підсумовує вже новий день, тож пост веде на /summary_last_day.
"""
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import src.summarizer.summarizer as summarizer_mod
import src.tools.config as config
import src.tools.handlers as handlers

KYIV = ZoneInfo("Europe/Kyiv")
CHAT = -100500


class _Placeholder:
    def __init__(self):
        self.edited = None

    async def edit_text(self, text, **kwargs):
        self.edited = text


class _Message:
    def __init__(self):
        self.placeholder = _Placeholder()
        self.replies = []

    async def reply_html(self, text):
        return self.placeholder

    async def reply_text(self, text):
        self.replies.append(text)


def _update():
    return SimpleNamespace(effective_chat=SimpleNamespace(id=CHAT), effective_message=_Message())


def _context(*args):
    return SimpleNamespace(args=list(args))


def _freeze(monkeypatch, now):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(handlers, "datetime", Frozen)


@pytest.fixture
def calls(monkeypatch):
    calls = []

    async def fake_summarize_day(chat, start, end, ctx, toxicity_level, command="summary_now"):
        calls.append({"start": start, "end": end, "toxicity": toxicity_level, "command": command})
        return None

    monkeypatch.setattr(handlers, "summarize_day", fake_summarize_day)
    monkeypatch.setattr(config, "ALLOWED_CHAT_IDS", {CHAT})
    return calls


async def test_last_day_after_midnight_is_previous_day(calls, monkeypatch):
    _freeze(monkeypatch, datetime(2026, 11, 23, 0, 3, tzinfo=KYIV))
    update = _update()

    await handlers.cmd_summary_last_day(update, _context("2"))

    assert calls == [{
        "start": datetime(2026, 11, 22, 0, 0, tzinfo=KYIV),
        "end": datetime(2026, 11, 23, 0, 0, tzinfo=KYIV),
        "toxicity": 2,
        "command": "summary_last_day",
    }]
    assert "22.11.2026" in update.effective_message.placeholder.edited


async def test_last_day_right_after_daily_post_is_that_day(calls, monkeypatch):
    _freeze(monkeypatch, datetime(2026, 11, 22, 23, 59, 30, tzinfo=KYIV))

    await handlers.cmd_summary_last_day(_update(), _context())

    assert calls[0]["start"] == datetime(2026, 11, 22, 0, 0, tzinfo=KYIV)
    assert calls[0]["toxicity"] == 9


async def test_summary_now_is_still_today_so_far(calls, monkeypatch):
    now = datetime(2026, 11, 23, 0, 3, tzinfo=KYIV)
    _freeze(monkeypatch, now)

    await handlers.cmd_summary_now(_update(), _context())

    assert calls[0]["start"] == datetime(2026, 11, 23, 0, 0, tzinfo=KYIV)
    assert calls[0]["end"] == now
    assert calls[0]["command"] == "summary_now"


async def test_bad_toxicity_hint_names_the_called_command(calls):
    update = _update()

    await handlers.cmd_summary_last_day(update, _context("abc"))

    assert calls == []
    assert "/summary_last_day [0-9]" in update.effective_message.replies[0]


async def test_safety_block_suggests_the_called_command(monkeypatch):
    """Порада знизити токсичність має вести на ту саму команду, а не на /summary_now."""
    async def rows(*args):
        return [{"text": "привіт"}]

    async def blocked(prompt, chat_id, schema):
        raise RuntimeError("Response blocked by safety filters")

    monkeypatch.setattr(summarizer_mod, "is_chat_configured", lambda chat_id: True)
    monkeypatch.setattr(summarizer_mod, "db_call", rows)
    monkeypatch.setattr(summarizer_mod, "build_messages_snippet", lambda rows: "snippet")
    monkeypatch.setattr(summarizer_mod, "resolve_provider", lambda chat_id, purpose: "openai")
    monkeypatch.setattr(summarizer_mod, "request_summary", blocked)

    text = await summarizer_mod.summarize_day(
        SimpleNamespace(id=CHAT),
        datetime(2026, 11, 22, 0, 0, tzinfo=KYIV),
        datetime(2026, 11, 23, 0, 0, tzinfo=KYIV),
        None,
        toxicity_level=1,
        command="summary_last_day",
    )

    assert "<code>/summary_last_day " in text
    assert "/summary_now" not in text
