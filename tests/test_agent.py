"""Тести агентного ядра — етапу збору фактів.

Перевіряємо контракт, а не саму модель: інструменти замкнені на свій чат,
відсутність фактів дає порожній рядок, збій агента не валить відповідь.
"""
import pytest

import src.tools.config as config
from src.agent import graph as graph_mod
from src.agent.tools import build_tools


def test_tools_are_bound_to_their_chat():
    """chat_id не має бути аргументом, який модель може підставити сама."""
    tools = build_tools(chat_id=42)
    names = {t.name for t in tools}
    assert names == {
        "summarize_chat", "search_chat_history", "describe_participant",
        "get_weather", "web_fetch",
    }

    for t in tools:
        assert "chat_id" not in t.args, (
            f"{t.name} приймає chat_id від моделі — можна дістати чужий чат"
        )


def test_every_tool_has_a_description():
    """Без опису модель не знає, коли інструмент доречний."""
    for t in build_tools(chat_id=1):
        assert t.description and len(t.description) > 30, t.name


class FakeAgent:
    def __init__(self, final_text, tool_calls=None):
        self.final_text = final_text
        self.tool_calls = tool_calls or []
        self.seen_config = None

    async def ainvoke(self, state, config=None):
        self.seen_config = config
        message = type("Msg", (), {"content": self.final_text, "tool_calls": []})
        return {"messages": [*state["messages"], message]}


@pytest.fixture
def fake_agent(monkeypatch):
    def install(final_text):
        agent = FakeAgent(final_text)
        monkeypatch.setattr(graph_mod, "create_agent", lambda **kw: agent)
        monkeypatch.setattr(graph_mod, "get_llm", lambda **kw: object())
        return agent

    return install


async def test_no_tools_needed_returns_empty(fake_agent):
    """NONE від агента означає «інструменти не потрібні» — далі йде звичайна відповідь."""
    fake_agent("NONE")
    assert await graph_mod.gather_facts(1, "просто побалакаємо") == ""


async def test_empty_answer_returns_empty(fake_agent):
    fake_agent("   ")
    assert await graph_mod.gather_facts(1, "привіт") == ""


async def test_facts_are_returned(fake_agent):
    fake_agent("Київ: +18°C, дощ")
    assert await graph_mod.gather_facts(1, "яка погода в Києві?") == "Київ: +18°C, дощ"


async def test_step_limit_is_passed(fake_agent):
    agent = fake_agent("NONE")
    await graph_mod.gather_facts(1, "щось")
    assert agent.seen_config["recursion_limit"] == config.AGENT_MAX_STEPS * 2


async def test_agent_failure_does_not_break_the_reply(monkeypatch):
    """Збій агента має лишати бота здатним відповісти без фактів."""
    import src.tools.handlers as handlers_mod
    from src.panbot.engine.core import PanBotEngine

    captured = []

    async def failing_agent(chat_id, user_message, **kwargs):
        raise RuntimeError("агент впав")

    async def mock_gen_resp(self, **kwargs):
        captured.append(kwargs["facts_block"])
        return "відповідь"

    monkeypatch.setattr(handlers_mod, "gather_facts", failing_agent)
    monkeypatch.setattr(PanBotEngine, "generate_response", mock_gen_resp)
    monkeypatch.setattr(config, "AGENT_CHAT_IDS", {1})
    monkeypatch.setattr(handlers_mod, "get_panbot_usage", lambda u, c, d: 0)
    monkeypatch.setattr(handlers_mod, "increment_panbot_usage", lambda u, c, d: 1)
    monkeypatch.setattr(handlers_mod, "get_custom_role", lambda c: None)

    import src.panbot.helpers as helpers_mod
    monkeypatch.setattr(helpers_mod, "get_user_traits", lambda u: {})

    from tests.test_panbot import FakeMessage

    msg = FakeMessage("яка погода?", user_id=5, message_id=1)
    assert await handlers_mod.get_panbot_response(msg) == "відповідь"
    assert captured == [""], "без фактів має піти порожній блок, а не падіння"


async def test_agent_is_skipped_for_chats_without_the_flag(monkeypatch):
    """Прапорець дозволяє викотити агента на один чат і порівняти з рештою."""
    import src.tools.handlers as handlers_mod
    from src.panbot.engine.core import PanBotEngine

    async def fail(*args, **kwargs):
        raise AssertionError("агент не мав викликатись у чаті без прапорця")

    async def mock_gen_resp(self, **kwargs):
        return "відповідь"

    monkeypatch.setattr(handlers_mod, "gather_facts", fail)
    monkeypatch.setattr(PanBotEngine, "generate_response", mock_gen_resp)
    monkeypatch.setattr(config, "AGENT_CHAT_IDS", set())
    monkeypatch.setattr(handlers_mod, "get_panbot_usage", lambda u, c, d: 0)
    monkeypatch.setattr(handlers_mod, "increment_panbot_usage", lambda u, c, d: 1)
    monkeypatch.setattr(handlers_mod, "get_custom_role", lambda c: None)

    import src.panbot.helpers as helpers_mod
    monkeypatch.setattr(helpers_mod, "get_user_traits", lambda u: {})

    from tests.test_panbot import FakeMessage

    msg = FakeMessage("яка погода?", user_id=5, message_id=1)
    assert await handlers_mod.get_panbot_response(msg) == "відповідь"


def test_native_search_is_counted_in_used_tools():
    """Вбудований пошук приходить блоком у content, а не в tool_calls."""
    message = type("M", (), {
        "tool_calls": [],
        "content": [
            {"type": "web_search_call", "status": "completed"},
            {"type": "text", "text": "результат"},
        ],
    })
    assert graph_mod._used_tools([message]) == ["web_search_call"]


def test_local_and_native_tools_are_both_counted():
    local = type("M", (), {"tool_calls": [{"name": "get_weather"}], "content": ""})
    native = type("M", (), {"tool_calls": [], "content": [{"type": "web_search_call"}]})
    assert graph_mod._used_tools([local, native]) == ["get_weather", "web_search_call"]


def test_text_property_is_preferred_over_method():
    """LangChain перевів .text із методу на property — підтримуємо обидва."""
    modern = type("M", (), {"text": "нове API", "content": "ігнорується"})()
    assert graph_mod._extract_text(modern) == "нове API"


def test_text_extracted_from_content_blocks():
    blocks = type("M", (), {
        "content": [
            {"type": "web_search_call"},
            {"type": "text", "text": "перший"},
            {"type": "text", "text": "другий"},
        ],
    })()
    # без .text взагалі — падати не має
    assert "перший" in graph_mod._extract_text(blocks)
    assert "другий" in graph_mod._extract_text(blocks)


# --- контекст розмови для агента ---

def test_context_keeps_last_messages_and_marks_the_bot():
    from langchain_core.messages import AIMessage, HumanMessage

    history = [HumanMessage(content=f"Оля: старе {i}") for i in range(20)] + [
        HumanMessage(content="Петро: порадь лазерний далекомір"),
        AIMessage(content="Бери Leica Disto D2"),
    ]
    context = graph_mod.format_context(history)
    lines = context.split("\n")
    assert len(lines) == graph_mod.CONTEXT_MESSAGES
    assert lines[-2:] == ["Петро: порадь лазерний далекомір", "Ботяндра: Бери Leica Disto D2"]
    assert "старе 0" not in context


def test_long_messages_are_trimmed():
    from langchain_core.messages import HumanMessage

    context = graph_mod.format_context([HumanMessage(content="Оля: " + "а" * 5000)])
    assert len(context) <= graph_mod.CONTEXT_CHARS + 1


async def test_agent_sees_context_and_current_message_separately(fake_agent):
    """Без контексту «скільки лейка коштує» агент шукав ціни садових лійок."""
    agent = fake_agent("NONE")
    seen = {}
    original = agent.ainvoke

    async def spy(state, config=None):
        seen["content"] = state["messages"][0].content
        return await original(state, config)

    agent.ainvoke = spy
    await graph_mod.gather_facts(1, "скільки лейка коштує?", context="Ботяндра: Бери Leica Disto D2")
    assert seen["content"].startswith("КОНТЕКСТ РОЗМОВИ")
    assert "Ботяндра: Бери Leica Disto D2" in seen["content"]
    assert seen["content"].endswith("ПОТОЧНЕ ПОВІДОМЛЕННЯ:\nскільки лейка коштує?")


async def test_without_context_agent_gets_bare_message(fake_agent):
    agent = fake_agent("NONE")
    seen = {}
    original = agent.ainvoke

    async def spy(state, config=None):
        seen["content"] = state["messages"][0].content
        return await original(state, config)

    agent.ainvoke = spy
    await graph_mod.gather_facts(1, "яка погода?")
    assert seen["content"] == "яка погода?"


async def test_one_history_feeds_both_agent_and_reply(monkeypatch):
    """Історію будуємо раз і віддаємо обом етапам."""
    from langchain_core.messages import AIMessage
    import src.tools.handlers as handlers_mod
    import src.panbot.helpers as helpers_mod
    from src.panbot.engine.core import PanBotEngine

    history = [AIMessage(content="Бери Leica Disto D2")]
    loads, seen = [], {}

    async def fake_load(self, message):
        loads.append(message.message_id)
        return history

    async def fake_facts(chat_id, user_message, image=None, context=""):
        seen["context"] = context
        return ""

    async def fake_gen(self, **kwargs):
        seen["history"] = kwargs["history"]
        return "ок"

    monkeypatch.setattr(PanBotEngine, "load_history", fake_load)
    monkeypatch.setattr(PanBotEngine, "generate_response", fake_gen)
    monkeypatch.setattr(handlers_mod, "gather_facts", fake_facts)
    monkeypatch.setattr(config, "AGENT_CHAT_IDS", {1})
    monkeypatch.setattr(handlers_mod, "get_panbot_usage", lambda u, c, d: 0)
    monkeypatch.setattr(handlers_mod, "increment_panbot_usage", lambda u, c, d: 1)
    monkeypatch.setattr(handlers_mod, "get_custom_role", lambda c: None)
    monkeypatch.setattr(helpers_mod, "get_user_traits", lambda u: {})

    from tests.test_panbot import FakeMessage

    await handlers_mod.get_panbot_response(
        FakeMessage("скільки лейка коштує?", user_id=5, message_id=3, reply_to_message_id=2)
    )
    assert loads == [3]
    assert seen["context"] == "Ботяндра: Бери Leica Disto D2"
    assert seen["history"] is history


# --- шлюз: агента кличемо, лише коли потрібні інструменти ---

def _route(p_tools):
    return [{"type": "choice", "name": "route", "choice": "tools" if p_tools >= 0.5 else "chat_only",
             "confidence": max(p_tools, 1 - p_tools),
             "probabilities": [{"value": "tools", "probability": p_tools},
                               {"value": "chat_only", "probability": 1 - p_tools}]}]


@pytest.mark.parametrize("p, expected", [(0.9, True), (0.25, True), (0.1, False)])
async def test_gate_threshold(monkeypatch, p, expected):
    seen = {}

    async def fake_decide(input_items, questions):
        seen["input"], seen["q"] = input_items, questions[0]
        return _route(p)

    monkeypatch.setattr(graph_mod.decisions, "decide", fake_decide)
    monkeypatch.setattr(config, "AGENT_GATE_THRESHOLD", 0.25)
    assert await graph_mod.needs_tools("яка погода?", context="Оля: їдемо в Карпати") is expected
    text = seen["input"][0]["content"][0]["text"]
    assert "Оля: їдемо в Карпати" in text and "яка погода?" in text, "рішення з контекстом розмови"
    assert [c["value"] for c in seen["q"]["choices"]] == ["tools", "chat_only"]


async def test_gate_failure_calls_agent_anyway():
    """Decisions недоступний (conftest) — агент однаково працює, як раніше."""
    assert await graph_mod.needs_tools("яка погода?") is True


async def test_gate_passes_image_to_decisions(monkeypatch):
    from src.panbot.vision import Image

    seen = {}

    async def fake_decide(input_items, questions):
        seen["content"] = input_items[0]["content"]
        return _route(0.9)

    monkeypatch.setattr(graph_mod.decisions, "decide", fake_decide)
    await graph_mod.needs_tools("що це за машина?", image=Image(data_url="data:image/jpeg;base64,AAA", from_reply=False))
    assert seen["content"][1] == {"type": "input_image", "image_url": "data:image/jpeg;base64,AAA", "detail": "low"}


async def test_handler_skips_agent_when_gate_says_no(monkeypatch):
    import src.tools.handlers as handlers_mod
    from src.panbot.engine.core import PanBotEngine

    async def fail(*args, **kwargs):
        raise AssertionError("агента не мали кликати")

    async def no_tools(*args, **kwargs):
        return False

    captured = []

    async def mock_gen_resp(self, **kwargs):
        captured.append(kwargs["facts_block"])
        return "відповідь"

    monkeypatch.setattr(handlers_mod, "needs_tools", no_tools)
    monkeypatch.setattr(handlers_mod, "gather_facts", fail)
    monkeypatch.setattr(PanBotEngine, "generate_response", mock_gen_resp)
    monkeypatch.setattr(config, "AGENT_CHAT_IDS", {1})
    monkeypatch.setattr(handlers_mod, "get_panbot_usage", lambda u, c, d: 0)
    monkeypatch.setattr(handlers_mod, "increment_panbot_usage", lambda u, c, d: 1)
    monkeypatch.setattr(handlers_mod, "get_custom_role", lambda c: None)

    import src.panbot.helpers as helpers_mod
    monkeypatch.setattr(helpers_mod, "get_user_traits", lambda u: {})
    from tests.test_panbot import FakeMessage

    msg = FakeMessage("як справи?", user_id=5, message_id=1)
    assert await handlers_mod.get_panbot_response(msg) == "відповідь"
    assert captured == [""]
