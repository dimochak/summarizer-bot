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

    async def fake_plan(message, user_text, has_photo, people=(), previous=None):
        state["planned"].append((user_text, has_photo))
        state["previous"] = previous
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
    monkeypatch.setattr(config, "IMAGE_CHAT_DAILY_LIMIT", 15)  # окремо перевіряємо особистий ліміт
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


@pytest.mark.parametrize("blocked, needle", [("user", "2 картинки на людину"), ("chat", "ліміт на всіх: 15")])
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

    async def fake_draw(msg, previous=None):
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


# --- правка власного малюнка без «намалюй» ---

PREVIOUS = "[намалював: A cat on a Kyiv embankment] Ось тобі кіт."


def bot_drawing_reply(text):
    reply = NS(message_id=51, photo=[NS(file_id="x")], from_user=NS(id=777, is_bot=True),
               text=None, caption="Ось тобі кіт.")
    return FakeMsg(text, reply_to=reply)


@pytest.fixture
def routing(monkeypatch):
    import src.tools.handlers as handlers_mod
    from src.panbot.models import ReplyDecision

    state = {"drawn": [], "asked": [], "edit": True, "previous": PREVIOUS,
             "draw_ask": False, "draw_asked": []}

    async def fake_draw(msg, previous=None):
        state["drawn"].append(previous)

    async def decision(msg):
        return ReplyDecision(reply=True)

    async def fake_previous(msg):
        return state["previous"] if msg.reply_to_message else None

    async def fake_edit(msg, previous):
        state["asked"].append(msg.text)
        return state["edit"]

    async def fake_draw_ask(text):
        state["draw_asked"].append(text)
        return state["draw_ask"]

    async def fake_respond(msg):
        # Звичайна текстова відповідь: фіксуємо й зупиняємось (обробник ловить збій сам).
        state["text_reply"] = msg.text
        raise RuntimeError("stop: далі вже не про малювання")

    monkeypatch.setattr(config, "IMAGE_CHAT_IDS", {CHAT_ID})
    monkeypatch.setattr(handlers_mod, "handle_draw", fake_draw)
    monkeypatch.setattr(handlers_mod, "should_reply_with_agent", decision)
    monkeypatch.setattr(handlers_mod, "previous_drawing", fake_previous)
    monkeypatch.setattr(handlers_mod, "is_edit_request", fake_edit)
    monkeypatch.setattr(handlers_mod, "is_draw_ask", fake_draw_ask)
    monkeypatch.setattr(handlers_mod, "_respond_with_progress", fake_respond)
    # Картинка — у реплаї (фото людини чи малюнок бота) або в самому повідомленні.
    monkeypatch.setattr(handlers_mod, "has_image", lambda m: bool(
        getattr(m, "photo", None) or getattr(m.reply_to_message, "photo", None)))
    state["mod"] = handlers_mod
    return state


async def test_implicit_edit_of_bot_drawing_redraws(routing):
    msg = bot_drawing_reply("а тепер з котом у шапці")
    assert await routing["mod"]._panbot_reply(msg, NS(id=CHAT_ID)) is True
    assert routing["drawn"] == [PREVIOUS], "правка — з записом про попередній малюнок"


async def test_comment_on_bot_drawing_is_not_an_edit(routing):
    routing["edit"] = False
    msg = bot_drawing_reply("ахаха топ")
    await routing["mod"]._panbot_reply(msg, NS(id=CHAT_ID))
    assert routing["drawn"] == [] and routing["asked"] == ["ахаха топ"]
    assert routing["text_reply"] == "ахаха топ", "звичайна текстова відповідь"


async def test_explicit_draw_in_reply_to_drawing_skips_classifier(routing):
    msg = bot_drawing_reply("ботяндра, перемалюй як Мурашко")
    await routing["mod"]._panbot_reply(msg, NS(id=CHAT_ID))
    assert routing["drawn"] == [PREVIOUS] and routing["asked"] == []


async def test_without_any_picture_classifier_is_not_asked(routing):
    text_msg = NS(message_id=9, photo=None, from_user=NS(id=5, is_bot=False), text="ну", caption=None)
    msg = FakeMsg("ботяндра, а тепер з котом", reply_to=text_msg)
    await routing["mod"]._panbot_reply(msg, NS(id=CHAT_ID))
    assert routing["asked"] == [] and routing["drawn"] == []
    assert routing["text_reply"] == "ботяндра, а тепер з котом", "звичайна текстова відповідь"


async def test_implicit_edit_of_someones_photo(routing):
    """«ботяндра, прибери людей з фону» у відповідь на фото учасника — правка без «намалюй»."""
    routing["previous"] = None
    human_photo = NS(message_id=9, photo=[NS(file_id="x")], from_user=NS(id=5, is_bot=False))
    msg = FakeMsg("ботяндра, прибери людей з фону", reply_to=human_photo)
    await routing["mod"]._panbot_reply(msg, NS(id=CHAT_ID))
    assert routing["asked"] == ["ботяндра, прибери людей з фону"]
    assert routing["drawn"] == [None], "не малюнок бота — без попереднього запису"


async def test_question_about_photo_stays_text_answer(routing):
    routing["previous"], routing["edit"] = None, False
    human_photo = NS(message_id=9, photo=[NS(file_id="x")], from_user=NS(id=5, is_bot=False))
    msg = FakeMsg("ботяндра, що тут написано?", reply_to=human_photo)
    await routing["mod"]._panbot_reply(msg, NS(id=CHAT_ID))
    assert routing["drawn"] == [] and routing["text_reply"] == "ботяндра, що тут написано?"


async def test_own_photo_with_caption_edit(routing):
    routing["previous"] = None
    msg = FakeMsg(None, photo=[NS(file_id="mine")])
    msg.caption = "ботяндра, зроби чорно-білим"
    await routing["mod"]._panbot_reply(msg, NS(id=CHAT_ID))
    assert len(routing["asked"]) == 1, "класифікатор питали про підпис до власного фото"
    assert routing["drawn"] == [None]


async def test_draw_ask_without_imperative_draws(routing):
    """«можеш намалювати…» регулярка не ловила — бот малював собаку з емодзі."""
    msg = FakeMsg("можеш намалювати мені хаскі у різдвяному светрі?")
    routing["draw_ask"] = True
    await routing["mod"]._panbot_reply(msg, NS(id=CHAT_ID))
    assert routing["draw_asked"] == ["можеш намалювати мені хаскі у різдвяному светрі?"]
    assert routing["drawn"] == [None] and "text_reply" not in routing


async def test_talk_about_drawing_stays_text(routing):
    msg = FakeMsg("я теж малював у дитинстві")
    await routing["mod"]._panbot_reply(msg, NS(id=CHAT_ID))
    assert routing["drawn"] == [] and routing["text_reply"] == "я теж малював у дитинстві"


async def test_explicit_draw_skips_draw_classifier(routing):
    await routing["mod"]._panbot_reply(FakeMsg("ботяндра, намалюй кота"), NS(id=CHAT_ID))
    assert routing["drawn"] == [None] and routing["draw_asked"] == []


async def test_new_drawing_asked_in_reply_to_photo(routing):
    """Не правка цього фото, а нове прохання — все одно малюємо, з фото як підказкою."""
    routing["previous"], routing["edit"], routing["draw_ask"] = None, False, True
    human_photo = NS(message_id=9, photo=[NS(file_id="x")], from_user=NS(id=5, is_bot=False))
    msg = FakeMsg("можеш намалювати такого ж кота, але в космосі?", reply_to=human_photo)
    await routing["mod"]._panbot_reply(msg, NS(id=CHAT_ID))
    assert len(routing["asked"]) == 1 and len(routing["draw_asked"]) == 1
    assert routing["drawn"] == [None]


async def test_draw_ask_without_picture_words_skips_decisions(monkeypatch):
    async def boom(*a, **k):
        raise AssertionError("Decisions не мали питати")

    monkeypatch.setattr(draw.decisions, "decide", boom)
    assert await draw.is_draw_ask("а що там з погодою?") is False
    assert await draw.is_draw_ask(None) is False


@pytest.mark.parametrize("p, expected", [(0.9, True), (0.5, True), (0.3, False)])
async def test_draw_ask_threshold(monkeypatch, p, expected):
    async def fake_decide(input_items, questions):
        return [{"type": "predicate", "name": "draw", "probability": p}]

    monkeypatch.setattr(draw.decisions, "decide", fake_decide)
    monkeypatch.setattr(config, "DRAW_MIN_PROBABILITY", 0.5)
    assert await draw.is_draw_ask("можеш намалювати кота?") is expected


async def test_draw_ask_failure_means_no():
    assert await draw.is_draw_ask("можеш намалювати кота?") is False


async def test_previous_drawing_only_for_bot_photos(monkeypatch):
    async def fake_db_call(func, chat_id, message_id):
        assert func.__name__ == "get_bot_drawing"
        return PREVIOUS

    monkeypatch.setattr(draw, "db_call", fake_db_call)
    monkeypatch.setattr(config, "BOT_USER_ID", 777)
    assert await draw.previous_drawing(bot_drawing_reply("а з котом")) == PREVIOUS
    human_photo = NS(message_id=9, photo=[NS(file_id="x")], from_user=NS(id=5))
    assert await draw.previous_drawing(FakeMsg("а з котом", reply_to=human_photo)) is None
    bot_text = NS(message_id=9, photo=None, from_user=NS(id=777))
    assert await draw.previous_drawing(FakeMsg("а з котом", reply_to=bot_text)) is None
    assert await draw.previous_drawing(FakeMsg("а з котом")) is None


async def test_edit_classifier_failure_means_no():
    """Decisions у тестах недоступний (conftest) — значить, звичайна відповідь."""
    assert await draw.is_edit_request(bot_drawing_reply("а з котом"), PREVIOUS) is False


@pytest.mark.parametrize("p, expected", [(0.9, True), (0.5, True), (0.3, False)])
async def test_edit_classifier_threshold(monkeypatch, p, expected):
    seen = {}

    async def fake_decide(input_items, questions):
        seen["text"] = input_items[0]["content"][0]["text"]
        return [{"type": "predicate", "name": "edit", "probability": p}]

    monkeypatch.setattr(draw.decisions, "decide", fake_decide)
    monkeypatch.setattr(config, "EDIT_MIN_PROBABILITY", 0.5)
    assert await draw.is_edit_request(bot_drawing_reply("а з котом"), PREVIOUS) is expected
    assert "малюнок бота: [намалював:" in seen["text"] and "а з котом" in seen["text"]


async def test_edit_passes_previous_to_planner_and_redraws_bot_image(env, monkeypatch):
    async def fake_photo(message):
        return b"bot-png"

    monkeypatch.setattr(draw, "_photo_bytes", fake_photo)
    await draw.handle_draw(bot_drawing_reply("а тепер вночі"), previous=PREVIOUS)
    kind, kwargs = env["images"].calls[0]
    assert kind == "edit" and kwargs["image"][1] == b"bot-png"
    assert env["previous"] == PREVIOUS
