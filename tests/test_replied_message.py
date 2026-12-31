"""Повідомлення, на яке відповідають: підпис медіа, позначка «не видно», запис в історію.

31.12 бот на «зроби резюме цього» під пересланим з каналу відео переказував
останній пост із фону: читав лише text (а в медіа текст — caption), а самого
поста Telegram боту не доставив, тож у базі його не було.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

import src.tools.config as config
import src.tools.handlers as handlers
from src.panbot.helpers import get_quoted_block, media_kind, replied_record

NOW = datetime.now(timezone.utc)
FIELDS = ("text", "caption", "photo", "video", "animation", "video_note", "voice", "audio",
          "sticker", "poll", "story", "document", "paid_media", "forward_origin", "sender_chat",
          "media_group_id", "quote", "reply_to_message", "has_protected_content", "has_media_spoiler")


def msg(message_id=1, user="Оля", user_id=5, date=NOW, **kw):
    base = dict.fromkeys(FIELDS)
    base.update(message_id=message_id, date=date,
                from_user=NS(id=user_id, full_name=user, username=None) if user else None)
    base.update(kw)
    return NS(**base)


def ask(reply, **kw):
    return msg(message_id=99, user="Тамара", text="Ботяндра, зроби резюме цього", reply_to_message=reply, **kw)


CHANNEL = NS(type="channel", chat=NS(title="Vae Victis ✙"))


# --- блок для промпту ---

def test_no_reply_no_block():
    assert get_quoted_block(msg(text="привіт")) == ""


def test_text_post_is_quoted_with_author():
    block = get_quoted_block(ask(msg(text="Звіт за рік: штурми зірвано")))
    assert "ПОВІДОМЛЕННЯ, НА ЯКЕ ВІДПОВІДАЮТЬ (від Оля)" in block
    assert '"Звіт за рік: штурми зірвано"' in block
    assert "бота" not in block, "старий заголовок «фрагмент бота» збивав модель"


def test_video_caption_is_read_and_video_flagged():
    reply = msg(video=NS(), caption="Огляд позицій під Покровськом", forward_origin=CHANNEL)
    block = get_quoted_block(ask(reply))
    assert '"Огляд позицій під Покровськом"' in block
    assert "переслано з «Vae Victis ✙»" in block and "[відео]" in block
    assert "Сам вміст «відео» ти не бачиш" in block


def test_media_without_text_tells_model_it_cannot_see_it():
    block = get_quoted_block(ask(msg(video=NS(), forward_origin=CHANNEL)))
    assert "Тексту немає — це відео, якого ти не бачиш" in block
    assert "не підставляй замість нього" in block


def test_unknown_content_without_text_is_also_flagged():
    assert "прямо скажи, що не бачиш його вмісту" in get_quoted_block(ask(msg()))


def test_photo_without_caption_points_to_the_picture():
    block = get_quoted_block(ask(msg(photo=[NS()])))
    assert "дивись на саму картинку" in block and "не бачиш" not in block


def test_partial_quote_is_kept():
    block = get_quoted_block(ask(msg(text="довгий текст про желе і скло"), quote=NS(text="про желе")))
    assert 'саме цей фрагмент: "про желе"' in block


def test_long_post_is_trimmed():
    block = get_quoted_block(ask(msg(text="я" * 10_000)))
    assert "я" * 4000 + "…" in block and "я" * 4001 not in block


def test_service_sender_uses_channel_title():
    reply = msg(user="Telegram", user_id=777000, text="пост каналу", sender_chat=NS(title="Канал чату"))
    assert "(від Канал чату)" in get_quoted_block(ask(reply))


# --- запис в історію ---

@pytest.mark.parametrize(("reply", "expected"), [
    (msg(text="звичайний текст"), "звичайний текст"),
    (msg(video=NS(), caption="підпис"), "[відео] підпис"),
    (msg(video=NS()), "[відео] (без тексту)"),
    (msg(paid_media=NS()), "[платне медіа] (без тексту)"),
    (msg(photo=[NS()]), None),
    (msg(sticker=NS()), None),
    (msg(), None),
])
def test_replied_record(reply, expected):
    assert replied_record(reply) == expected


def test_media_kind_prefers_specific_types():
    assert media_kind(msg(animation=NS(), document=NS())) == "гіфка"
    assert media_kind(msg(text="x")) is None


@pytest.fixture
def db(monkeypatch):
    calls = {"rows": [], "added": True}

    async def fake_db_call(func, *args):
        calls["rows"].append((func.__name__, args))
        return calls["added"]

    monkeypatch.setattr(handlers, "db_call", fake_db_call)
    return calls


CHAT = NS(id=-100)


async def test_unseen_replied_message_is_stored(db):
    reply = msg(message_id=1544288, video=NS(), caption="Огляд", forward_origin=CHANNEL, media_group_id="g")
    await handlers.remember_replied(ask(reply), CHAT)
    (name, args), = db["rows"]
    assert name == "add_message"
    assert args[:2] == (-100, 1544288) and args[3:6] == (None, "Оля", "[відео] Огляд")
    assert args[6] is None, "відповіді на інше в Telegram не вкладені — ланцюжок далі не відомий"


async def test_no_reply_or_old_or_photo_is_not_stored(db, monkeypatch):
    monkeypatch.setattr(config, "DB_RETENTION_DAYS", 30)
    await handlers.remember_replied(msg(text="без реплаю"), CHAT)
    await handlers.remember_replied(ask(msg(text="давнє", date=NOW - timedelta(days=40))), CHAT)
    await handlers.remember_replied(ask(msg(photo=[NS()])), CHAT)
    assert db["rows"] == []


async def test_db_failure_does_not_break_the_reply(monkeypatch):
    async def broken(func, *args):
        raise RuntimeError("db down")

    monkeypatch.setattr(handlers, "db_call", broken)
    await handlers.remember_replied(ask(msg(text="x")), CHAT)  # не кидає


# --- діагностика особистих ---

async def test_private_update_logs_types_not_content(monkeypatch):
    lines = []
    monkeypatch.setattr(config.log, "info", lambda text: lines.append(text))
    forwarded = msg(message_id=7, video=NS(), caption="таємний підпис", forward_origin=CHANNEL,
                    media_group_id="g", has_protected_content=True)
    await handlers.log_private_update(NS(effective_message=forwarded), None)
    (line,) = lines
    assert "fields=caption,video" in line and "text_len=14" in line
    assert "forwarded=channel" in line and "media_group=yes" in line and "protected=True" in line
    assert "таємний" not in line, "вміст особистих повідомлень у лог не пишемо"
    assert "unknown=none" in line


async def test_private_update_logs_unknown_field_names(monkeypatch):
    lines = []
    monkeypatch.setattr(config.log, "info", lambda text: lines.append(text))
    odd = msg(forward_origin=CHANNEL, api_kwargs={"live_photo": {"caption": "таємниця"}, "foo": 1})
    await handlers.log_private_update(NS(effective_message=odd), None)
    assert "fields=none" in lines[0] and "unknown=foo,live_photo{caption:str}" in lines[0]
    assert "таємниця" not in lines[0]


async def test_unknown_dict_fields_log_structure_without_values(monkeypatch):
    lines = []
    monkeypatch.setattr(config.log, "info", lambda text: lines.append(text))
    rich = {"text": "секретний текст", "entities": [{"type": "bold", "offset": 0}],
            "media": {"type": "video", "video": {"file_id": "abc", "duration": 10}}, "items": []}
    odd = msg(forward_origin=CHANNEL, api_kwargs={"rich_message": rich, "forward_date": 1})
    await handlers.log_private_update(NS(effective_message=odd), None)
    line = lines[0]
    assert ("unknown=forward_date,rich_message{text:str, entities[1×{type:str, offset:int}], "
            "media{type:str, video{file_id:str, duration:int}}, items[]}") in line
    assert "секретний" not in line and "abc" not in line and "video:" not in line.split("media{type:str, ")[1][:6]


# --- пости у форматі rich_message (поле, якого не знає python-telegram-bot) ---

RICH = {"rich_message": {"blocks": [
    {"type": "heading", "text": "Підсумки року"},
    {"type": "photo", "photo": {"file_id": "x"}},
    {"type": "paragraph", "text": "  Штурми зірвано.  "},
    {"type": "paragraph", "text": ""},
    "сміття",
]}}


def test_rich_message_text_is_read_from_blocks():
    from src.panbot.helpers import message_body, rich_text
    post = msg(forward_origin=CHANNEL, api_kwargs=RICH)
    assert rich_text(post) == "Підсумки року\nШтурми зірвано."
    assert message_body(post) == "Підсумки року\nШтурми зірвано."
    assert media_kind(post) == "довгий пост"


@pytest.mark.parametrize("extra", [None, {}, {"rich_message": None}, {"rich_message": {"blocks": "x"}},
                                   {"rich_message": {"blocks": [{"text": 5}]}}])
def test_rich_message_malformed_gives_empty_text(extra):
    from src.panbot.helpers import rich_text
    assert rich_text(msg(api_kwargs=extra)) == ""


def test_quoted_rich_post_is_given_whole():
    block = get_quoted_block(ask(msg(forward_origin=CHANNEL, api_kwargs=RICH)))
    assert "переслано з «Vae Victis ✙» [довгий пост]" in block
    assert '"Підсумки року\nШтурми зірвано."' in block
    assert "не бачиш" not in block


def test_replied_rich_post_is_recorded():
    assert replied_record(msg(api_kwargs=RICH)) == "[довгий пост] Підсумки року\nШтурми зірвано."


async def test_on_message_stores_rich_post_without_replying(db, monkeypatch):
    monkeypatch.setattr(config, "KNOWN_CHAT_IDS", {-100})
    replied = []

    async def no_call(*args):
        replied.append(args)

    monkeypatch.setattr(handlers, "_call_or_rules", no_call)
    monkeypatch.setattr(handlers, "schedule_reaction", lambda *a: replied.append(a))
    post = msg(message_id=1544288, forward_origin=CHANNEL, api_kwargs=RICH)
    await handlers.on_message(NS(effective_message=post, effective_chat=NS(id=-100)), None)
    stored = [args for name, args in db["rows"] if name == "add_message"]
    assert stored and stored[0][1] == 1544288
    assert stored[0][5] == "[довгий пост] Підсумки року\nШтурми зірвано."
    assert replied == [], "на сам пересланий пост бот не реагує й не відповідає"
