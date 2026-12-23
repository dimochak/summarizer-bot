"""«Ботяндра, намалюй…»: розпізнавання прохання, ліміти, відмови й перемальовка фото."""
import base64
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest
from openai import BadRequestError

import src.draw.handler as draw
import src.tools.config as config

CHAT_ID = -100500
NOW = datetime(2026, 12, 23, 20, 0, tzinfo=timezone.utc)
PNG = b"\x89PNG fake"


# --- що вважається проханням ---

@pytest.mark.parametrize("text", [
    "ботяндра, намалюй кота на Русанівці",
    "Ботяндра, НАМАЛЮЙТЕ нам щось",
    "ботяндра, перемалюй це як Мурашко",
    "ботяндра, домалюй йому корону",
    "ботяндра, нарисуй BMW",
    "ботяндра, зобрази Сихів у 2077",
    "ботяндра, згенеруй картинку з пивом",
])
def test_draw_requests_recognized(text):
    assert draw.is_draw_request(text)


@pytest.mark.parametrize("text", [
    "ботяндра, я вчора малював цілий вечір",
    "ботяндра, що на малюнку?",
    "ботяндра, згенеруй ідею на вихідні",
    "",
    None,
])
def test_other_messages_are_not_draw_requests(text):
    assert not draw.is_draw_request(text)


# --- обробка ---

class FakeMsg:
    def __init__(self, text="ботяндра, намалюй кота", reply_to=None, photo=None):
        self.text = text
        self.caption = None
        self.message_id = 50
        self.from_user = NS(id=1, full_name="Петро")
        self.chat = NS(id=CHAT_ID, send_action=self._action)
        self.reply_to_message = reply_to
        self.photo = photo
        self.document = None
        self.replies, self.photos, self.actions = [], [], []

    async def _action(self, action):
        self.actions.append(action)

    async def reply_text(self, text, **kwargs):
        self.replies.append(text)

    async def reply_photo(self, photo, caption=None, **kwargs):
        self.photos.append((photo, caption))
        return NS(message_id=51, date=NOW)


class FakeImages:
    def __init__(self, error=None):
        self.error = error
        self.calls = []

    async def _result(self, kind, kwargs):
        self.calls.append((kind, kwargs))
        if self.error:
            raise self.error
        return NS(data=[NS(b64_json=base64.b64encode(PNG).decode())],
                  usage=NS(input_tokens=40, output_tokens=1756))

    async def generate(self, **kwargs):
        return await self._result("generate", kwargs)

    async def edit(self, **kwargs):
        return await self._result("edit", kwargs)


@pytest.fixture
def env(monkeypatch):
    state = {"blocked": None, "released": [], "stored": [], "planned": []}

    async def fake_db_call(func, *args, **kwargs):
        name = getattr(func, "__name__", "")
        if name == "claim_image_slot":
            state["claim"] = args
            return state["blocked"]
        if name == "release_image_slot":
            state["released"].append(args)
            return None
        if name == "add_message":
            state["stored"].append(args)
            return None
        return func(*args, **kwargs)

    state["people"] = []
    state["plan_faces"] = []

    async def fake_plan(message, user_text, has_photo, people=()):
        state["planned"].append((user_text, has_photo))
        state["plan_people"] = list(people)
        return draw.DrawPlan(image_prompt="A cat on a Kyiv embankment, illustration",
                             caption="Ось тобі кіт. Не дякуй <3", faces=state["plan_faces"])

    async def fake_people(message):
        return state["people"]

    images = FakeImages()
    state["images"] = images
    monkeypatch.setattr(draw, "db_call", fake_db_call)
    monkeypatch.setattr(draw, "plan_drawing", fake_plan)
    monkeypatch.setattr(draw, "resolve_people", fake_people)
    monkeypatch.setattr(draw, "_openai", lambda: NS(images=images))
    monkeypatch.setattr(config, "IMAGE_DAILY_LIMIT", 2)
    monkeypatch.setattr(config, "IMAGE_CHAT_DAILY_LIMIT", 15)
    monkeypatch.setattr(config, "IMAGE_MODEL_NAME", "gpt-image-2.6-flare")
    monkeypatch.setattr(config, "IMAGE_QUALITY", "high")
    monkeypatch.setattr(config, "IMAGE_SIZE", "1024x1024")
    monkeypatch.setattr(config, "BOT_USER_ID", 777)
    return state


async def test_draws_and_replies_with_photo(env):
    msg = FakeMsg()
    await draw.handle_draw(msg)

    kind, kwargs = env["images"].calls[0]
    assert kind == "generate"
    assert kwargs["model"] == "gpt-image-2.6-flare" and kwargs["quality"] == "high"
    assert kwargs["size"] == "1024x1024"
    assert msg.photos == [(PNG, "Ось тобі кіт. Не дякуй &lt;3")], "підпис екранований для HTML"
    assert msg.replies == [] and env["released"] == []
    # ліміти: 2 на людину, 15 на чат
    assert env["claim"][0:2] == (1, CHAT_ID) and env["claim"][3:] == (2, 15)


async def test_drawing_is_remembered_in_history(env):
    """Без запису «перемалюй з котом» наступним повідомленням не мав би контексту."""
    await draw.handle_draw(FakeMsg())
    stored = env["stored"][0]
    assert stored[0] == CHAT_ID and stored[1] == 51 and stored[2] == 777
    assert stored[5].startswith("[намалював: A cat on a Kyiv embankment")
    assert stored[6] == 50, "відповідь на прохання"


@pytest.mark.parametrize("blocked, needle", [("user", "2 картинки на людину"), ("chat", "15 картинок")])
async def test_limits_reply_without_drawing(env, blocked, needle):
    env["blocked"] = blocked
    msg = FakeMsg()
    await draw.handle_draw(msg)
    assert env["images"].calls == [] and env["planned"] == []
    assert needle in msg.replies[0]


async def test_moderation_refusal_returns_slot(env):
    env["images"].error = BadRequestError(
        "Your request was rejected by the safety system", response=NS(request=None, status_code=400, headers={}),
        body={"code": "moderation_blocked"},
    )
    env["images"].error.code = "moderation_blocked"
    msg = FakeMsg()
    await draw.handle_draw(msg)
    assert msg.replies == [draw.REFUSED_TEXT]
    assert len(env["released"]) == 1, "відмова не зʼїдає ліміт"
    assert msg.photos == []


async def test_failure_returns_slot_and_apologizes(env):
    env["images"].error = RuntimeError("timeout")
    msg = FakeMsg()
    await draw.handle_draw(msg)
    assert msg.replies == [draw.FAILED_TEXT] and len(env["released"]) == 1


async def test_reply_to_photo_redraws_it(env, monkeypatch):
    async def fake_photo(message):
        return b"jpeg-bytes"

    monkeypatch.setattr(draw, "_photo_bytes", fake_photo)
    msg = FakeMsg("ботяндра, перемалюй це як Мурашко")
    await draw.handle_draw(msg)
    kind, kwargs = env["images"].calls[0]
    assert kind == "edit" and kwargs["image"][1] == b"jpeg-bytes"
    assert env["planned"] == [("ботяндра, перемалюй це як Мурашко", True)]


# --- маршрутизація в обробнику ---

@pytest.mark.parametrize("enabled, drawn", [(True, True), (False, False)])
async def test_panbot_routes_draw_only_where_enabled(monkeypatch, enabled, drawn):
    import src.tools.handlers as handlers_mod
    from src.panbot.models import ReplyDecision

    calls = []

    async def fake_draw(msg):
        calls.append(msg)

    async def decision(msg):
        return ReplyDecision(reply=False)

    async def no_react(*a, **k):
        return None

    monkeypatch.setattr(config, "IMAGE_CHAT_IDS", {CHAT_ID} if enabled else set())
    monkeypatch.setattr(handlers_mod, "handle_draw", fake_draw)
    monkeypatch.setattr(handlers_mod, "should_reply_with_agent", decision)
    monkeypatch.setattr(handlers_mod, "_react", no_react)

    msg = FakeMsg("ботяндра, намалюй кота")
    assert await handlers_mod._panbot_reply(msg, NS(id=CHAT_ID)) is True
    assert bool(calls) is drawn


def test_capabilities_mention_drawing_only_where_enabled(monkeypatch):
    from src.panbot.capabilities import describe_capabilities

    monkeypatch.setattr(config, "IMAGE_CHAT_IDS", {CHAT_ID})
    assert "Малюю картинки" in describe_capabilities(CHAT_ID)
    assert "Малюю картинки" not in describe_capabilities(-1)


# --- контекст для малювання ---

@pytest.fixture
def captured_plan(monkeypatch):
    """Що саме бачить модель, яка готує опис і підпис."""
    from langchain_core.messages import AIMessage, HumanMessage

    seen = {}
    history = [HumanMessage(f"Учасник{i}: репліка про тему {i}") for i in range(80)]
    history.append(AIMessage("я на Позняках не бував"))

    class FakeHistory:
        def __init__(self, chat_id, current_message_id, reply_to_id=None, **kw):
            seen["reply_to_id"] = reply_to_id

        @property
        def messages(self):
            return history

    class FakeLLM:
        async def ainvoke(self, messages):
            seen["prompt"] = messages[-1].content
            seen["system"] = messages[0].content
            return draw.DrawPlan(image_prompt="x", caption="y")

    async def fake_db_call(func, *a, **k):
        return func(*a, **k)

    monkeypatch.setattr(draw, "ChatContextHistory", FakeHistory)
    monkeypatch.setattr(draw, "get_structured_llm", lambda *a, **k: FakeLLM())
    monkeypatch.setattr(draw, "db_call", fake_db_call)
    return seen


async def test_plan_sees_wide_background_not_just_last_lines(captured_plan):
    """На «як ти бачиш наш чат» 8 останніх реплік мало — картинка чіплялась за них."""
    await draw.plan_drawing(FakeMsg("ботяндра, намалюй, як ти бачиш наш чат"), "намалюй чат", False)
    prompt = captured_plan["prompt"]
    assert "Учасник21: репліка про тему 21" in prompt, "60 останніх, а не 8"
    assert "Учасник20:" not in prompt
    assert "Ботяндра: я на Позняках" in prompt
    assert "УСЬОГО фону" in captured_plan["system"]


async def test_plan_gets_replied_summary_in_full_plus_background(captured_plan):
    summary = "Підсумок дня: " + "тема " * 500
    reply_to = NS(message_id=40, text=summary, caption=None, from_user=NS(full_name="PanBot"))
    msg = FakeMsg("ботяндра, намалюй чат за цим самарі", reply_to=reply_to)
    await draw.plan_drawing(msg, msg.text, False)
    prompt = captured_plan["prompt"]
    assert captured_plan["reply_to_id"] is None, "фон чату — і для реплаю"
    assert "ПОВІДОМЛЕННЯ, НА ЯКЕ ВІДПОВІДАЄ ПРОХАННЯ:\nPanBot: Підсумок дня:" in prompt
    assert len(summary) > 600 and summary[:2000] in prompt, "самарі не обрізане до 600"


async def test_faces_from_plan_go_to_generator(env):
    from src.draw.faces import Person

    env["people"] = [
        Person(1, "Петро", "автор прохання", consent=True, face=b"face-petro"),
        Person(5, "Вова", "згаданий", consent=False),
    ]
    env["plan_faces"] = ["F1", "F2"]
    await draw.handle_draw(FakeMsg("ботяндра, намалюй мене з @vovin"))
    kind, kwargs = env["images"].calls[0]
    assert kind == "edit" and kwargs["image"][1] == b"face-petro", "одне обличчя — без згоди Вови"
    assert "F1 is the person in input image 1" in kwargs["prompt"]
    assert "F2 is" not in kwargs["prompt"]
    assert [p.name for p in env["plan_people"]] == ["Петро", "Вова"]


async def test_draws_without_faces_if_people_lookup_fails(env, monkeypatch):
    async def broken(message):
        raise RuntimeError("telegram down")

    monkeypatch.setattr(draw, "resolve_people", broken)
    msg = FakeMsg()
    await draw.handle_draw(msg)
    assert env["images"].calls[0][0] == "generate" and msg.photos
