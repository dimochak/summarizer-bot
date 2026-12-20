"""Ботяндра бачить картинку, про яку його питають."""
import base64
from types import SimpleNamespace

import pytest

import src.tools.config as config
import src.panbot.vision as vision
from src.panbot.vision import Image, fetch_image, find_image, with_image

PNG = b"\x89PNG\r\n\x1a\nfake"


class FakeFile:
    def __init__(self, data=PNG, fail=False):
        self.data, self.fail = data, fail

    async def download_as_bytearray(self):
        if self.fail:
            raise RuntimeError("Telegram лежить")
        return bytearray(self.data)


class FakeMedia:
    def __init__(self, width=1280, height=960, file_size=1000, data=PNG, fail=False, mime_type=None):
        self.width, self.height, self.file_size = width, height, file_size
        self.mime_type = mime_type
        self._file = FakeFile(data, fail)
        self.downloads = 0

    async def get_file(self):
        self.downloads += 1
        return self._file


def message(photo=None, document=None, reply_to=None, text=None, caption=None):
    return SimpleNamespace(
        photo=photo or [], document=document, reply_to_message=reply_to,
        text=text, caption=caption,
    )


# --- що саме показуємо ---

def test_own_photo_wins_over_replied_one():
    own = FakeMedia()
    other = FakeMedia()
    media, mime, from_reply = find_image(message(photo=[own], reply_to=message(photo=[other])))
    assert media is own and mime == "image/jpeg" and from_reply is False


def test_photo_from_replied_message():
    other = FakeMedia()
    media, _, from_reply = find_image(message(text="ботяндра, що тут?", reply_to=message(photo=[other])))
    assert media is other and from_reply is True


def test_image_document_is_used_with_its_mime():
    doc = FakeMedia(mime_type="image/png")
    media, mime, _ = find_image(message(document=doc))
    assert media is doc and mime == "image/png"


@pytest.mark.parametrize("mime", ["image/heic", "image/svg+xml", "application/pdf", None])
def test_unsupported_documents_are_skipped(mime):
    assert find_image(message(document=FakeMedia(mime_type=mime))) is None


def test_no_image_anywhere():
    assert find_image(message(text="ботяндра", reply_to=message(text="привіт"))) is None


def test_largest_size_that_fits_is_picked():
    """Найбільший варіант Telegram (2560px) — зайві токени; беремо до 1600px."""
    small, medium, huge = FakeMedia(320, 240), FakeMedia(1280, 960), FakeMedia(2560, 1920)
    media, _, _ = find_image(message(photo=[small, medium, huge]))
    assert media is medium


def test_smallest_size_when_none_fits():
    a, b = FakeMedia(2000, 3000), FakeMedia(4000, 6000)
    media, _, _ = find_image(message(photo=[b, a]))
    assert media is a


# --- завантаження ---

async def test_fetch_returns_data_url():
    image = await fetch_image(message(document=FakeMedia(mime_type="image/png")))
    assert image == Image(
        data_url="data:image/png;base64," + base64.b64encode(PNG).decode(), from_reply=False
    )


async def test_too_big_is_not_downloaded():
    big = FakeMedia(mime_type="image/png", file_size=vision.MAX_BYTES + 1)
    assert await fetch_image(message(document=big)) is None
    assert big.downloads == 0


async def test_download_failure_means_no_image():
    """Збій завантаження не має ламати відповідь — просто без картинки."""
    assert await fetch_image(message(photo=[FakeMedia(fail=True)])) is None


async def test_nothing_to_fetch():
    assert await fetch_image(message(text="ботяндра")) is None


def test_with_image_builds_multimodal_content():
    assert with_image("текст", None) == "текст"
    content = with_image("текст", Image("data:image/jpeg;base64,AAA", from_reply=True))
    assert content == [
        {"type": "text", "text": "текст"},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAA"}},
    ]


# --- картинка доходить до моделі ---

async def test_engine_attaches_image_to_current_message(monkeypatch):
    from src.panbot.engine import core as core_mod

    seen = []

    class FakeLLM:
        async def ainvoke(self, messages):
            seen.append(messages)
            return SimpleNamespace(response="бачу кота")

    class FakeHistory:
        def __init__(self, **kwargs):
            self.messages = []

    monkeypatch.setattr(core_mod, "get_structured_llm", lambda *a, **k: FakeLLM())
    monkeypatch.setattr(core_mod, "ChatContextHistory", FakeHistory)
    monkeypatch.setattr(core_mod, "describe_capabilities", lambda chat_id: "- щось")

    msg = SimpleNamespace(
        chat=SimpleNamespace(id=1), message_id=5,
        reply_to_message=SimpleNamespace(message_id=4),
    )
    image = Image("data:image/jpeg;base64,AAA", from_reply=True)
    reply = await core_mod.PanBotEngine().generate_response(
        message=msg, quoted_block="", traits_block="", user_name="Оля",
        user_message="ботяндра, що тут?", image=image,
    )

    assert reply == "бачу кота"
    current = seen[0][-1].content
    assert current[1] == {"type": "image_url", "image_url": {"url": image.data_url}}
    assert "ботяндра, що тут?" in current[0]["text"]
    assert "на яке людина відповідає" in current[0]["text"]
    assert all(isinstance(m.content, str) for m in seen[0][:-1]), "картинка лише в поточному"


async def test_engine_without_image_sends_plain_text(monkeypatch):
    from src.panbot.engine import core as core_mod

    seen = []

    class FakeLLM:
        async def ainvoke(self, messages):
            seen.append(messages)
            return SimpleNamespace(response="ок")

    monkeypatch.setattr(core_mod, "get_structured_llm", lambda *a, **k: FakeLLM())
    monkeypatch.setattr(core_mod, "ChatContextHistory", lambda **k: SimpleNamespace(messages=[]))
    monkeypatch.setattr(core_mod, "describe_capabilities", lambda chat_id: "- щось")

    msg = SimpleNamespace(chat=SimpleNamespace(id=1), message_id=5, reply_to_message=None)
    await core_mod.PanBotEngine().generate_response(
        message=msg, quoted_block="", traits_block="", user_name="Оля", user_message="привіт",
    )
    assert isinstance(seen[0][-1].content, str)
    assert "картинку" not in seen[0][-1].content


async def test_image_goes_to_agent_and_reply(monkeypatch):
    """Підпис до фото — це питання, а картинка йде і агенту, і фінальній відповіді."""
    import src.tools.handlers as handlers_mod
    import src.panbot.helpers as helpers_mod
    from src.panbot.engine.core import PanBotEngine

    image = Image("data:image/jpeg;base64,AAA", from_reply=False)
    calls = {}

    async def fake_fetch(message):
        return image

    async def fake_facts(chat_id, user_message, image=None, context=""):
        calls["facts"] = (user_message, image)
        return ""

    async def fake_gen(self, **kwargs):
        calls["reply"] = (kwargs["user_message"], kwargs["image"])
        return "це кіт"

    monkeypatch.setattr(handlers_mod, "fetch_image", fake_fetch)
    monkeypatch.setattr(handlers_mod, "gather_facts", fake_facts)
    monkeypatch.setattr(PanBotEngine, "generate_response", fake_gen)
    monkeypatch.setattr(config, "AGENT_CHAT_IDS", {1})
    monkeypatch.setattr(handlers_mod, "get_panbot_usage", lambda u, c, d: 0)
    monkeypatch.setattr(handlers_mod, "increment_panbot_usage", lambda u, c, d: 1)
    monkeypatch.setattr(handlers_mod, "get_custom_role", lambda c: None)
    monkeypatch.setattr(helpers_mod, "get_user_traits", lambda u: {})

    from tests.test_panbot import FakeMessage

    msg = FakeMessage(None, user_id=5, message_id=1)
    msg.caption = "ботяндра, хто це?"

    assert await handlers_mod.get_panbot_response(msg) == "це кіт"
    assert calls["facts"] == ("ботяндра, хто це?", image)
    assert calls["reply"] == ("ботяндра, хто це?", image)


# --- фото з підписом ---

def _photo_update(caption, chat_id):
    user = SimpleNamespace(id=7, username="olia", full_name="Оля")
    msg = SimpleNamespace(
        message_id=11, caption=caption, photo=[SimpleNamespace(file_unique_id="u1")],
        document=None, from_user=user, reply_to_message=None, date=None,
    )
    chat = SimpleNamespace(id=chat_id)
    return SimpleNamespace(message=msg, channel_post=None, effective_chat=chat), msg


@pytest.fixture
def photo_env(monkeypatch):
    import src.tools.handlers as handlers_mod

    state = {"stored": [], "panbot": [], "rules": []}

    async def fake_db_call(func, *args, **kwargs):
        if func.__name__ == "add_message":
            state["stored"].append(args[5])
        if func.__name__ == "should_reply":
            return "ботяндра" in (args[0].caption or "")
        return None  # дубліката немає

    async def fake_panbot(msg, chat):
        if "ботяндра" not in (msg.caption or ""):
            return False
        state["panbot"].append(msg.message_id)
        return True

    monkeypatch.setattr(handlers_mod, "db_call", fake_db_call)
    monkeypatch.setattr(handlers_mod, "_panbot_reply", fake_panbot)
    monkeypatch.setattr(handlers_mod, "schedule_reaction", lambda *a, **k: None)
    monkeypatch.setattr(handlers_mod, "schedule_rules", lambda ctx, m: state["rules"].append(m.message_id))
    monkeypatch.setattr(config, "PANBOT_CHAT_IDS", {1})
    return handlers_mod, state


async def test_photo_caption_is_stored_and_answered(photo_env):
    handlers_mod, state = photo_env
    update, _ = _photo_update("ботяндра, що тут написано?", chat_id=1)

    await handlers_mod.on_photo(update, SimpleNamespace())

    assert state["stored"] == ["[🖼 фото] ботяндра, що тут написано?"]
    assert state["panbot"] == [11]


async def test_photo_without_caption_is_not_a_call(photo_env):
    handlers_mod, state = photo_env
    update, _ = _photo_update(None, chat_id=1)

    await handlers_mod.on_photo(update, SimpleNamespace())

    assert state["stored"] == [] and state["panbot"] == []


async def test_photo_caption_outside_panbot_chats_is_only_stored(photo_env):
    handlers_mod, state = photo_env
    update, _ = _photo_update("ботяндра, що тут?", chat_id=2)

    await handlers_mod.on_photo(update, SimpleNamespace())

    assert state["stored"] == ["[🖼 фото] ботяндра, що тут?"]
    assert state["panbot"] == []
