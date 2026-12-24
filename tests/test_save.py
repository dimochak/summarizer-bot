"""«save» у відповідь на картинку — картинка в особисті."""
from datetime import datetime, timezone

import pytest
from telegram import Chat, Message, PhotoSize, Update, User
from telegram.error import BadRequest, Forbidden
from telegram.ext import MessageHandler

import src.save.handler as save_mod
import src.tools.config as config

CHAT_ID = -100500
NOW = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)
CHAT = Chat(CHAT_ID, Chat.SUPERGROUP)
PETRO = User(1, "Петро", False)
PHOTO = Message(message_id=10, date=NOW, chat=CHAT, from_user=User(2, "Оля", False),
                photo=(PhotoSize("fid", "uid", 100, 100),))
TEXT = Message(message_id=11, date=NOW, chat=CHAT, from_user=User(2, "Оля", False), text="привіт")


def update(text, reply_to=PHOTO):
    return Update(1, message=Message(message_id=20, date=NOW, chat=CHAT, from_user=PETRO,
                                     text=text, reply_to_message=reply_to))


# --- що вважається командою ---

@pytest.mark.parametrize("text", ["save", "Save", "SAVE!", "  save.  "])
def test_save_variants_match(text):
    assert MessageHandler(save_mod.SAVE_FILTER, lambda *a: None).check_update(update(text))


@pytest.mark.parametrize("text", ["save me", "збережи це", "please save", "saved"])
def test_other_text_does_not_match(text):
    assert not MessageHandler(save_mod.SAVE_FILTER, lambda *a: None).check_update(update(text))


def test_save_without_reply_does_not_match():
    assert not MessageHandler(save_mod.SAVE_FILTER, lambda *a: None).check_update(update("save", None))


# --- обробка ---

class FakeMsg:
    def __init__(self, reply_to):
        self.from_user = PETRO
        self.reply_to_message = reply_to
        self.replies = []
        self.reactions = []

    async def reply_text(self, text, **kwargs):
        self.replies.append(text)

    async def set_reaction(self, emoji):
        self.reactions.append(emoji)


class FakeBot:
    username = "fake_panbot"

    def __init__(self, error=None):
        self.error = error
        self.copied = []

    async def copy_message(self, chat_id, from_chat_id, message_id):
        if self.error:
            raise self.error
        self.copied.append((chat_id, from_chat_id, message_id))

    async def copy_messages(self, chat_id, from_chat_id, message_ids):
        if self.error:
            raise self.error
        self.copied.append((chat_id, from_chat_id, tuple(message_ids)))


def run(msg, bot, chat_id=CHAT_ID):
    upd = type("U", (), {"effective_message": msg, "effective_chat": type("C", (), {"id": chat_id})()})()
    ctx = type("Ctx", (), {"bot": bot})()
    return save_mod.on_save(upd, ctx)


@pytest.fixture(autouse=True)
def known_chat(monkeypatch):
    monkeypatch.setattr(config, "KNOWN_CHAT_IDS", {CHAT_ID})


async def test_picture_sent_to_private_chat():
    msg, bot = FakeMsg(PHOTO), FakeBot()
    await run(msg, bot)
    assert bot.copied == [(PETRO.id, CHAT_ID, PHOTO.message_id)], "в особисті тому, хто написав save"
    assert msg.reactions == ["👍"] and msg.replies == [], "успіх — реакцією, без повідомлень у чат"


async def test_user_who_never_started_bot_gets_link():
    msg = FakeMsg(PHOTO)
    await run(msg, FakeBot(Forbidden("bot can't initiate conversation with a user")))
    assert len(msg.replies) == 1
    assert "https://t.me/fake_panbot?start=save" in msg.replies[0]
    assert msg.reactions == []


async def test_protected_content_explained():
    msg = FakeMsg(PHOTO)
    await run(msg, FakeBot(BadRequest("Message can't be copied")))
    assert msg.replies and "не можна скопіювати" in msg.replies[0]


async def test_save_on_text_message_ignored():
    msg, bot = FakeMsg(TEXT), FakeBot()
    await run(msg, bot)
    assert bot.copied == [] and msg.replies == [] and msg.reactions == []


async def test_unknown_chat_ignored():
    msg, bot = FakeMsg(PHOTO), FakeBot()
    await run(msg, bot, chat_id=-1)
    assert bot.copied == []


async def test_failed_reaction_does_not_break_save():
    class NoReactions(FakeMsg):
        async def set_reaction(self, emoji):
            raise BadRequest("Reactions are disabled")

    msg, bot = NoReactions(PHOTO), FakeBot()
    await run(msg, bot)
    assert bot.copied, "картинку надіслано, хоч реакцію поставити не вийшло"


async def test_start_in_private_explains_usage():
    replies = []

    class Msg:
        async def reply_text(self, text, **kwargs):
            replies.append(text)

    await save_mod.cmd_start(type("U", (), {"effective_message": Msg()})(), None)
    assert "save" in replies[0]


# --- «save» не має запускати відповідь бота ---

@pytest.mark.parametrize("text, asked", [("save", False), ("ботяндра, а ти що скажеш?", True)])
async def test_save_reply_does_not_reach_panbot(monkeypatch, text, asked):
    """Якщо картинку надіслав сам бот, «save» — це ще й відповідь боту."""
    import src.tools.handlers as handlers_mod

    calls = []

    async def fake_db_call(func, *args, **kwargs):
        return None

    async def fake_decision(message):
        calls.append(message)
        return None

    monkeypatch.setattr(config, "KNOWN_CHAT_IDS", {CHAT_ID})
    monkeypatch.setattr(config, "PANBOT_CHAT_IDS", {CHAT_ID})
    monkeypatch.setattr(handlers_mod, "db_call", fake_db_call)
    monkeypatch.setattr(handlers_mod, "schedule_reaction", lambda *a: None)
    monkeypatch.setattr(handlers_mod, "should_reply_with_agent", fake_decision)

    upd = update(text)
    await handlers_mod.on_message(upd, type("Ctx", (), {"application": None})())
    assert bool(calls) is asked


# --- лотерея для людей зі списку: статичні 46% ---

@pytest.fixture
def lottery(monkeypatch):
    state = {"roll": 0.0}
    monkeypatch.setattr(config, "SAVE_LOTTERY_USER_IDS", {PETRO.id})
    monkeypatch.setattr(save_mod, "_roll", lambda: state["roll"])
    return state


@pytest.mark.parametrize("roll, delivered", [(0.0, True), (0.459, True), (0.46, False), (0.99, False)])
async def test_lottery_is_static_46_percent(lottery, roll, delivered):
    lottery["roll"] = roll
    msg, bot = FakeMsg(PHOTO), FakeBot()
    await run(msg, bot)
    assert bool(bot.copied) is delivered


async def test_lottery_lose_mocks_and_tells_46_percent(lottery):
    lottery["roll"] = 0.9
    msg, bot = FakeMsg(PHOTO), FakeBot()
    await run(msg, bot)
    assert bot.copied == [] and msg.reactions == []
    assert len(msg.replies) == 1 and "46%" in msg.replies[0]


async def test_lottery_chance_does_not_change(lottery):
    """Ні виграші, ні програші шанс не зсувають: після серії він той самий."""
    for roll in (0.1, 0.1, 0.9, 0.9, 0.9):
        lottery["roll"] = roll
        await run(FakeMsg(PHOTO), FakeBot())
    lottery["roll"] = 0.45
    msg, bot = FakeMsg(PHOTO), FakeBot()
    await run(msg, bot)
    assert bot.copied, "0.45 < 46% і після будь-якої історії"


async def test_users_outside_lottery_always_get_picture(lottery, monkeypatch):
    monkeypatch.setattr(config, "SAVE_LOTTERY_USER_IDS", {999})
    lottery["roll"] = 0.99
    msg, bot = FakeMsg(PHOTO), FakeBot()
    await run(msg, bot)
    assert bot.copied


async def test_save_on_text_ignored_even_in_lottery(lottery):
    lottery["roll"] = 0.99
    msg = FakeMsg(TEXT)
    await run(msg, FakeBot())
    assert msg.replies == []


def test_lose_phrases_all_show_chance():
    for phrase in save_mod.LOTTERY_LOSE_PHRASES:
        assert "{chance}%" in phrase


# --- пости анонімних адмінів ---

ANON_ADMIN_POST = Message(
    message_id=12, date=NOW, chat=CHAT,
    from_user=User(1087968824, "Group", True, username="GroupAnonymousBot"),
    sender_chat=CHAT, photo=(PhotoSize("fid2", "uid2", 100, 100),),
)


async def test_anonymous_admin_post_cannot_be_saved_and_says_so():
    msg, bot = FakeMsg(ANON_ADMIN_POST), FakeBot()
    await run(msg, bot)
    assert bot.copied == [] and msg.reactions == []
    assert msg.replies == [save_mod.ANON_ADMIN_TEXT], "прямо в чат, а не мовчки"
    assert "адмін" not in msg.replies[0], "без наголосу, що це адмін"


async def test_anonymous_admin_post_no_lottery_for_lottery_users(lottery):
    lottery["roll"] = 0.99
    msg = FakeMsg(ANON_ADMIN_POST)
    await run(msg, FakeBot())
    assert msg.replies == [save_mod.ANON_ADMIN_TEXT], "без глузування лотереї"


# --- альбом: усі фото одним повідомленням ---

def album_photo(message_id):
    return Message(message_id=message_id, date=NOW, chat=CHAT, from_user=User(2, "Оля", False),
                   photo=(PhotoSize("fid", f"uid{message_id}", 100, 100),), media_group_id="album-1")


@pytest.fixture
def album_in_db(monkeypatch):
    state = {"ids": [30, 31, 32], "asked": []}

    def lookup(chat_id, group):
        state["asked"].append((chat_id, group))
        if isinstance(state["ids"], Exception):
            raise state["ids"]
        return state["ids"]

    monkeypatch.setattr(save_mod, "get_media_group_message_ids", lookup)
    return state


async def test_album_copied_whole_in_one_call(album_in_db):
    """Відповіли на друге фото альбому — в особисті йде весь альбом разом."""
    msg, bot = FakeMsg(album_photo(31)), FakeBot()
    await run(msg, bot)
    assert album_in_db["asked"] == [(CHAT_ID, "album-1")]
    assert bot.copied == [(PETRO.id, CHAT_ID, (30, 31, 32))]
    assert msg.reactions == ["👍"]


async def test_album_unknown_to_db_saves_the_one_photo(album_in_db):
    # Альбом, надісланий до появи запису media_group_id, — як раніше, одне фото.
    album_in_db["ids"] = []
    msg, bot = FakeMsg(album_photo(31)), FakeBot()
    await run(msg, bot)
    assert bot.copied == [(PETRO.id, CHAT_ID, 31)]


async def test_album_lookup_failure_still_saves_the_photo(album_in_db):
    album_in_db["ids"] = RuntimeError("db down")
    msg, bot = FakeMsg(album_photo(31)), FakeBot()
    await run(msg, bot)
    assert bot.copied == [(PETRO.id, CHAT_ID, 31)]


async def test_single_photo_does_not_query_albums(album_in_db):
    await run(FakeMsg(PHOTO), FakeBot())
    assert album_in_db["asked"] == []


async def test_album_forbidden_gives_start_link(album_in_db):
    msg = FakeMsg(album_photo(31))
    await run(msg, FakeBot(Forbidden("bot can't initiate conversation with a user")))
    assert "start=save" in msg.replies[0]
