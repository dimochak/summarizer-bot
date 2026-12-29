"""Карикатура дня: вибірка дня, підпис у межах ліміту, пост фото чи текстом."""
from datetime import datetime
from types import SimpleNamespace as NS
from zoneinfo import ZoneInfo

import pytest
from openai import BadRequestError

import src.tools.config as config
import src.tools.scheduler as scheduler
from src.daily_cartoon import cartoon as dc

KYIV = ZoneInfo("Europe/Kyiv")
DAY_START = datetime(2026, 12, 29, 0, 0, tzinfo=KYIV)
DAY_END = datetime(2026, 12, 30, 0, 0, tzinfo=KYIV)
CHAT_ID = -100


def row(mid, text, user_id=1, name="Оля"):
    return {"message_id": mid, "user_id": user_id, "full_name": name, "text": text}


# --- вибірка дня ---

def test_day_digest_marks_hot_posts_and_skips_bot():
    rows = [row(1, "кава  закінчилась\nзнову"), row(2, "я бот", user_id=config.BOT_USER_ID), row(3, "")]
    assert dc.day_digest(rows, {1: 4}) == "Оля 🔥4: кава закінчилась знову"


def test_day_digest_marks_replies_by_author():
    rows = [row(1, "хто за піцу?", name="Оля"), {**row(2, "я!", name="Петро"), "reply_to_message_id": 1}]
    assert dc.day_digest(rows, {}).split("\n")[1] == "Петро ↩ Оля: я!"


def test_day_digest_over_budget_keeps_hot_and_spreads_over_the_day():
    rows = [row(i, f"повідомлення номер {i:03d} " + "x" * 50) for i in range(300)]
    digest = dc.day_digest(rows, {5: 9}, budget=3000)
    assert len(digest) <= 3000 + 100
    assert "🔥9" in digest, "пост з реакціями — завжди"
    assert "номер 000" in digest and "номер 29" in digest.split("\n")[-1], "і ранок, і вечір"


# --- підпис ---

def compose(parts, comment=""):
    head = "<b>#Підсумки_дня — 29.12.2026</b>\n\n" + (f"<i>{comment}</i>\n\n" if comment else "")
    return head + "\n\n".join(parts) + "\n\n<i>Повний підсумок дня — /summary_last_day</i>"


def test_visible_length_ignores_tags_and_counts_emoji_twice():
    assert scheduler.visible_length('<b>a&amp;b</b> <a href="x">🔥</a>') == len("a&b ") + 2


def test_fit_caption_keeps_everything_when_short():
    stats = "<b>📊 Цифри дня</b>\n💬 100 повідомлень\n🤖 Ботяндру смикали 3 рази"
    text = scheduler.fit_caption(compose, stats, "<b>🔥 Топ</b>\n1. пост", "Ну й день")
    assert "Ботяндру" in text and "🔥 Топ" in text and "Ну й день" in text


def test_fit_caption_drops_bottom_stat_lines_first():
    stats = "\n".join(["<b>📊 Цифри дня</b>", "💬 пульс"] + [f"рядок {i} " + "я" * 120 for i in range(10)])
    top = "<b>🔥 Топ</b>\n" + "\n".join(f"{i}. пост" for i in range(5))
    text = scheduler.fit_caption(compose, stats, top, "коментар")
    assert scheduler.visible_length(text) <= scheduler.TELEGRAM_CAPTION_LIMIT
    assert "💬 пульс" in text and "рядок 0" in text and "рядок 9" not in text
    assert "🔥 Топ" in text and "коментар" in text


def test_fit_caption_falls_back_to_top_only():
    stats = "<b>📊 Цифри дня</b>\n" + "я" * 1100
    text = scheduler.fit_caption(compose, stats, "<b>🔥 Топ</b>\n1. пост", "коментар")
    assert "Цифри дня" not in text and "🔥 Топ" in text and "коментар" in text


# --- пост ---

class Bot:
    def __init__(self, photo_fails=False):
        self.photos, self.texts, self.photo_fails = [], [], photo_fails

    async def get_chat(self, chat_id):
        return NS(id=chat_id)

    async def send_photo(self, **kwargs):
        if self.photo_fails:
            raise RuntimeError("telegram down")
        self.photos.append(kwargs)
        return NS(message_id=77, date=DAY_END)

    async def send_message(self, **kwargs):
        self.texts.append(kwargs)
        return NS(message_id=78, date=DAY_END)


@pytest.fixture
def day(monkeypatch):
    async def stats(chat, start_ts, end_ts, day):
        return "<b>📊 Цифри дня</b>\n💬 100 повідомлень"

    async def top(chat, start_ts, end_ts):
        return "<b>🔥 Топ-1 за реакціями</b>\n1. посилання — 👍 3 — Петро"

    remembered = []

    async def remember(chat_id, message_id, ts, cartoon):
        remembered.append((chat_id, message_id, cartoon.caption))

    monkeypatch.setattr(scheduler, "day_stats_block", stats)
    monkeypatch.setattr(scheduler, "top_posts_block", top)
    monkeypatch.setattr(scheduler, "remember_cartoon", remember)
    monkeypatch.setattr(config, "IMAGE_CHAT_IDS", {CHAT_ID})
    monkeypatch.setattr(config, "DAILY_CARTOON", True)
    return remembered


def with_cartoon(monkeypatch, result):
    calls = []

    async def make(chat_id, start_ts, end_ts):
        calls.append((chat_id, start_ts, end_ts))
        return result

    monkeypatch.setattr(scheduler, "make_daily_cartoon", make)
    return calls


async def post(bot):
    await scheduler.send_daily_summary_to_chat(NS(bot=bot), CHAT_ID, DAY_START, DAY_END)


async def test_daily_post_is_photo_with_digest_in_caption(monkeypatch, day):
    calls = with_cartoon(monkeypatch, dc.Cartoon(b"png", "Чат знову рятував світ <з кавою>", "a cartoon"))
    bot = Bot()
    await post(bot)
    assert bot.texts == [] and len(bot.photos) == 1
    caption = bot.photos[0]["caption"]
    assert caption.startswith("<b>#Підсумки_дня — 29.12.2026</b>")
    assert "<i>Чат знову рятував світ &lt;з кавою&gt;</i>" in caption
    assert "Цифри дня" in caption and "Топ-1" in caption and "/summary_last_day" in caption
    assert calls == [(CHAT_ID, int(DAY_START.timestamp()), int(DAY_END.timestamp()))]
    assert day == [(CHAT_ID, 77, "Чат знову рятував світ <з кавою>")], "малюнок — в історію"


async def test_daily_post_falls_back_to_text_without_cartoon(monkeypatch, day):
    with_cartoon(monkeypatch, None)
    bot = Bot()
    await post(bot)
    assert bot.photos == [] and "Цифри дня" in bot.texts[0]["text"]


async def test_daily_post_falls_back_to_text_when_photo_fails(monkeypatch, day):
    with_cartoon(monkeypatch, dc.Cartoon(b"png", "коментар", "a cartoon"))
    bot = Bot(photo_fails=True)
    await post(bot)
    assert len(bot.texts) == 1 and day == []


@pytest.mark.parametrize(("chats", "flag"), [(set(), True), ({CHAT_ID}, False)])
async def test_no_cartoon_outside_image_chats_or_when_off(monkeypatch, day, chats, flag):
    monkeypatch.setattr(config, "IMAGE_CHAT_IDS", chats)
    monkeypatch.setattr(config, "DAILY_CARTOON", flag)
    calls = with_cartoon(monkeypatch, dc.Cartoon(b"png", "x", "y"))
    bot = Bot()
    await post(bot)
    assert calls == [] and bot.photos == [] and len(bot.texts) == 1


# --- малювання ---

@pytest.fixture
def fake_models(monkeypatch):
    state = {"render": None, "plan": dc.DailyCartoon(image_prompt="a cartoon", caption="  Ну   й день " + "!" * 300)}

    async def plan(chat_id, start_ts, end_ts):
        return state["plan"]

    async def render(prompt, photo):
        if state["render"]:
            raise state["render"]
        assert photo is None, "карикатура з нуля, без чиїхось фото"
        return b"png", None

    monkeypatch.setattr(dc, "plan_cartoon", plan)
    monkeypatch.setattr(dc, "render", render)
    return state


async def test_make_daily_cartoon_trims_caption(fake_models):
    cartoon = await dc.make_daily_cartoon(CHAT_ID, 0, 1)
    assert cartoon.image == b"png" and cartoon.caption.startswith("Ну й день !")
    assert len(cartoon.caption) <= dc.CAPTION_CHARS + 1


async def test_make_daily_cartoon_swallows_errors(fake_models):
    fake_models["render"] = BadRequestError("blocked", response=NS(status_code=400, request=None, headers={}), body=None)
    assert await dc.make_daily_cartoon(CHAT_ID, 0, 1) is None
    fake_models["render"] = RuntimeError("boom")
    assert await dc.make_daily_cartoon(CHAT_ID, 0, 1) is None
    fake_models["plan"] = None
    fake_models["render"] = None
    assert await dc.make_daily_cartoon(CHAT_ID, 0, 1) is None


# --- два кроки: теми дня, потім карикатура ---

def topic(title, people=3):
    return dc.Topic(title=title, summary=f"про {title}", details=[f"цитата з {title}"], people=people)


@pytest.mark.parametrize(("best", "expected"), [(1, "баклажан"), (7, "світло"), (0, "світло")])
def test_best_topic_falls_back_to_first(best, expected):
    topics = dc.DayTopics(topics=[topic("світло"), topic("баклажан")], best=best)
    assert topics.best_topic().title == expected


def test_best_topic_none_without_topics():
    assert dc.DayTopics().best_topic() is None


async def test_plan_cartoon_draws_only_the_best_topic(monkeypatch):
    prompts = []

    class FakeLLM:
        def __init__(self, schema):
            self.schema = schema

        async def ainvoke(self, messages):
            prompts.append((self.schema, messages[1].content))
            if self.schema is dc.DayTopics:
                return dc.DayTopics(topics=[topic("світло"), topic("баклажан після обіду")], best=1, why="смішно")
            return dc.DailyCartoon(image_prompt="eggplant", caption="ок")

    async def fake_db_call(func, *args):
        if func.__name__ == "get_messages_between":
            return [row(1, "лягаю баклажаном"), row(2, "світла нема", user_id=2, name="Петро")]
        return [{"message_id": 1, "reactors": 5}]

    monkeypatch.setattr(dc, "db_call", fake_db_call)
    monkeypatch.setattr(dc, "get_structured_llm", lambda schema, **kw: FakeLLM(schema))
    plan = await dc.plan_cartoon(CHAT_ID, 0, 1)
    assert plan.image_prompt == "eggplant"
    (s1, day_text), (s2, brief) = prompts
    assert s1 is dc.DayTopics and "Оля 🔥5: лягаю баклажаном" in day_text and "Петро: світла нема" in day_text
    assert s2 is dc.DailyCartoon
    assert "ТЕМА: баклажан після обіду" in brief and "цитата з баклажан" in brief and "світло" not in brief


async def test_plan_cartoon_none_on_empty_day(monkeypatch):
    async def fake_db_call(func, *args):
        return []

    monkeypatch.setattr(dc, "db_call", fake_db_call)
    assert await dc.plan_cartoon(CHAT_ID, 0, 1) is None
