"""Кеш OpenAI: незмінний початок запиту, заморожена історія, точки кешу, лог вартості."""
from types import SimpleNamespace as NS

import pytest
from langchain_core.messages import AIMessage, HumanMessage

import src.panbot.history.manager as history_mod
import src.tools.config as config
from src.panbot.engine import core as core_mod
from src.panbot.history.manager import ChatContextHistory, HistoryWindow
from src.panbot.prompts.factory import render_context, render_static
from src.panbot.vision import Image

BOT = 777
CHAT = -100321


@pytest.fixture(autouse=True)
def bot_id(monkeypatch):
    monkeypatch.setattr(config, "BOT_USER_ID", BOT)


class Chat:
    """Синтетичний чат: повідомлення додаються, history читає їх як із БД."""

    def __init__(self):
        self.rows = []

    def add(self, text, user_id=5, name="Оля"):
        mid = len(self.rows) + 1
        self.rows.append({"message_id": mid, "user_id": user_id, "full_name": name, "username": None,
                          "text": text, "ts_utc": 1000 + mid, "reply_to_message_id": None})

    def window(self, monkeypatch, current_id=10**6) -> HistoryWindow:
        monkeypatch.setattr(ChatContextHistory, "_fetch_messages",
                            lambda self_, start, end: list(reversed(self.rows)))
        return ChatContextHistory(chat_id=CHAT, current_message_id=current_id).messages


@pytest.fixture
def small_budget(monkeypatch):
    # Кожне повідомлення ~10 токенів: заморожуємо ~100, хвіст до ~50.
    monkeypatch.setattr(history_mod, "FROZEN_TOKENS", 100)
    monkeypatch.setattr(history_mod, "TAIL_TOKENS", 50)


# --- заморожена історія ---

def test_frozen_part_stays_identical_while_chat_moves(monkeypatch, small_budget):
    chat = Chat()
    for i in range(30):
        chat.add(f"репліка номер {i} про каву")
    first = chat.window(monkeypatch)
    assert first.frozen_count > 0 and first.tail == []

    chat.add("нова репліка про світло")
    chat.add("ще одна", user_id=BOT)
    second = chat.window(monkeypatch)
    assert second.frozen == first.frozen, "початок запиту не зсунувся — кеш влучить"
    assert [m.content for m in second.tail] == ["Оля: нова репліка про світло", "ще одна"]


def test_refreezes_when_tail_outgrows_limit(monkeypatch, small_budget):
    chat = Chat()
    for i in range(30):
        chat.add(f"репліка номер {i} про каву")
    first = chat.window(monkeypatch)
    for i in range(20):
        chat.add(f"нова репліка {i} про маршрутки")
    second = chat.window(monkeypatch)
    assert second.frozen != first.frozen, "хвіст переріс ліміт — заморожено заново"
    assert second.frozen[-1].content == "Оля: нова репліка 19 про маршрутки"
    assert second.tail == []


def test_frozen_part_ends_with_human_message(monkeypatch, small_budget):
    """Точку кешу OpenAI приймає лише в повідомленні людини."""
    chat = Chat()
    for i in range(10):
        chat.add(f"репліка {i}")
    chat.add("відповідь бота", user_id=BOT)
    window = chat.window(monkeypatch)
    assert isinstance(window.frozen[-1], HumanMessage)
    assert [m.content for m in window.tail] == ["відповідь бота"]


def test_refreezes_if_frozen_start_left_the_window(monkeypatch, small_budget):
    chat = Chat()
    for i in range(30):
        chat.add(f"репліка номер {i} про каву")
    chat.window(monkeypatch)
    chat.rows = chat.rows[25:]  # старі повідомлення випали з 48-годинного вікна
    window = chat.window(monkeypatch)
    assert window.frozen[0].content == "Оля: репліка номер 25 про каву"


def test_thread_is_not_frozen(monkeypatch):
    monkeypatch.setattr(ChatContextHistory, "_fetch_reply_chain", lambda self, mid, max_depth=25: [
        {"message_id": 2, "user_id": BOT, "full_name": "PanBot", "username": None, "text": "я бот", "ts_utc": 2},
        {"message_id": 1, "user_id": 5, "full_name": "Оля", "username": None, "text": "привіт", "ts_utc": 1},
    ])
    window = ChatContextHistory(chat_id=CHAT, current_message_id=3, reply_to_id=2).messages
    assert window.frozen_count == 0 and [m.content for m in window] == ["Оля: привіт", "я бот"]


# --- запит до Responses API ---

def test_responses_input_order_and_breakpoints():
    history = HistoryWindow([HumanMessage("Оля: а"), AIMessage("бот: б"), HumanMessage("Петро: в"),
                             HumanMessage("Марта: г"), AIMessage("бот: д")], frozen_count=3)
    image = Image(data_url="data:image/jpeg;base64,AAA", from_reply=False)
    items = core_mod.build_responses_input("СТАТИКА", history, "ПРОФІЛЬ", "Тобі пише Оля: е", image)

    roles = [i["role"] for i in items]
    assert roles == ["developer", "user", "assistant", "user", "user", "assistant", "developer", "user"]
    marked = [n for n, i in enumerate(items) if "prompt_cache_breakpoint" in i["content"][0]]
    assert marked == [0, 3], "після незмінної частини й після останнього замороженого"
    assert items[0]["content"][0]["text"] == "СТАТИКА"
    assert items[6]["content"][0]["text"] == "ПРОФІЛЬ", "змінне — після історії"
    assert items[7]["content"][1] == {"type": "input_image", "image_url": image.data_url}
    assert items[2]["content"][0]["type"] == "output_text"


def test_responses_input_without_context_or_frozen():
    items = core_mod.build_responses_input("С", HistoryWindow([HumanMessage("Оля: а")]), "", "питання", None)
    assert [i["role"] for i in items] == ["developer", "user", "user"]
    assert "prompt_cache_breakpoint" not in items[1]["content"][0], "без замороженого — лише точка статики"


def test_static_part_has_nothing_per_person():
    """Незмінна частина однакова для всіх у чаті — інакше кеш не влучатиме."""
    a = render_static("", "- вмію щось")
    assert a == render_static("", "- вмію щось")
    assert "Творцем" not in a and "ПРО СПІВРОЗМОВНИКА" not in a
    context = render_context(is_creator=True, custom_role="", rule_block="", facts_block="",
                             quoted_block="", traits_block="")
    assert "Творцем" in context


# --- двигун: OpenAI напряму, Gemini через LangChain ---

class FakeResponses:
    def __init__(self):
        self.calls = []

    async def parse(self, **kwargs):
        self.calls.append(kwargs)
        usage = NS(input_tokens=20000, output_tokens=100,
                   input_tokens_details=NS(cached_tokens=18000, cache_write_tokens=0))
        return NS(output_parsed=NS(response="ок"), usage=usage)


@pytest.fixture
def engine_env(monkeypatch):
    monkeypatch.setattr(core_mod, "describe_capabilities", lambda chat_id: "- щось")
    fake = FakeResponses()
    monkeypatch.setattr(core_mod, "_openai", lambda: NS(responses=fake))
    return fake


async def test_openai_chat_uses_responses_with_explicit_cache(monkeypatch, engine_env):
    monkeypatch.setattr(core_mod, "resolve_provider", lambda chat_id, purpose: "openai")
    monkeypatch.setattr(config, "OPENAI_MODEL_NAME", "gpt-6.2-sol")
    monkeypatch.setattr(config, "OPENAI_REASONING_EFFORT", "low")
    msg = NS(chat=NS(id=CHAT), message_id=5, reply_to_message=None)
    reply = await core_mod.PanBotEngine().generate_response(
        message=msg, quoted_block="", traits_block="Опис: кавоман", user_name="Оля",
        user_message="привіт", history=HistoryWindow([HumanMessage("Петро: x")], frozen_count=1),
    )
    call = engine_env.calls[0]
    assert reply == "ок"
    assert call["extra_body"] == {"prompt_cache_options": {"mode": "explicit"}}
    assert call["reasoning"] == {"effort": "low"} and call["model"] == "gpt-6.2-sol"
    assert "кавоман" in call["input"][-2]["content"][0]["text"], "профіль — у змінній частині"


async def test_gemini_chat_puts_context_into_current_message(monkeypatch, engine_env):
    seen = []

    class FakeLLM:
        async def ainvoke(self, messages):
            seen.append(messages)
            return NS(response="ок")

    monkeypatch.setattr(core_mod, "resolve_provider", lambda chat_id, purpose: "gemini")
    monkeypatch.setattr(core_mod, "get_structured_llm", lambda *a, **k: FakeLLM())
    msg = NS(chat=NS(id=CHAT), message_id=5, reply_to_message=None)
    await core_mod.PanBotEngine().generate_response(
        message=msg, quoted_block="", traits_block="Опис: кавоман", user_name="Оля",
        user_message="привіт", history=[HumanMessage("Петро: x")],
    )
    messages = seen[0]
    assert messages[0].type == "system" and "кавоман" not in messages[0].content
    assert "кавоман" in messages[-1].content and "Тобі пише Оля" in messages[-1].content
    assert engine_env.calls == []


def test_usage_line_estimates_cost(monkeypatch):
    usage = NS(input_tokens=20000, output_tokens=100,
               input_tokens_details=NS(cached_tokens=18000, cache_write_tokens=0))
    line = core_mod.usage_line("gpt-6.2-sol", usage)
    # 2000 звичайних × $2 + 18000 × $2 × 0.05 + 100 × $10 = $0.0068
    assert "читання 18000" in line and "≈$0.0068" in line
    assert "≈$" not in core_mod.usage_line("unknown-model", usage)


async def test_older_model_gets_no_cache_options(monkeypatch, engine_env):
    """gpt-5.2 відхиляє prompt_cache_options з 400 — для таких моделей без точок кешу."""
    monkeypatch.setattr(core_mod, "resolve_provider", lambda chat_id, purpose: "openai")
    monkeypatch.setattr(config, "OPENAI_MODEL_NAME", "gpt-5.2")
    msg = NS(chat=NS(id=CHAT), message_id=5, reply_to_message=None)
    await core_mod.PanBotEngine().generate_response(
        message=msg, quoted_block="", traits_block="", user_name="Оля", user_message="привіт",
        history=HistoryWindow([HumanMessage("Петро: x")], frozen_count=1),
    )
    call = engine_env.calls[0]
    assert "extra_body" not in call
    assert not any("prompt_cache_breakpoint" in part for item in call["input"] for part in item["content"])


# --- решта викликів sol: без запису в кеш, крім агента ---

@pytest.mark.parametrize("purpose, expected", [
    ("chat", {"mode": "explicit"}), ("traits", {"mode": "explicit"}),
    ("summary", {"mode": "explicit"}), ("agent", None),
])
def test_single_shot_calls_skip_cache_writes(monkeypatch, purpose, expected):
    """Автоматичний кеш писав увесь вхід за 1.25 ціни: $4.52 з $5.93 на sol за тиждень."""
    from src.core.llm import get_llm

    monkeypatch.setattr(config, "OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(config, "OPENAI_MODEL_NAME", "gpt-6.2-sol")
    for name in ("AGENT_OPENAI_MODEL_NAME", "TRAITS_MODEL_NAME"):
        monkeypatch.setattr(config, name, "")
    llm = get_llm(purpose=purpose, provider="openai")
    assert (llm.extra_body or {}).get("prompt_cache_options") == expected


def test_older_models_get_no_cache_options(monkeypatch):
    from src.core.llm import get_llm

    monkeypatch.setattr(config, "OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(config, "OPENAI_MODEL_NAME", "gpt-5.2")
    assert not (get_llm(purpose="chat", provider="openai").extra_body or {})
