"""«Відповідати чи лише реакція?» — через Decisions API, а не окремий виклик чат-моделі."""
from types import SimpleNamespace as NS

import pytest

import src.tools.config as config
from src.panbot.engine import core


@pytest.mark.parametrize("text, expected", [
    ("Ботяндра банку", True), ("ботяндра, ти тут?", True), ("  — Ботяндрік, привіт", True),
    ("ботяндро, глянь", True), ("Пан бот, хто такий Crasher?", True),
    ("Блет. Ботяндра, банку", False), ("ботяндрою користуюсь", False),
    ("пан ботаник", False), ("Ботяндр нам ізмєняє?", False), (None, False),
])
def test_addresses_bot(text, expected):
    assert core.addresses_bot(text) is expected


def _answers(reply, like=0.5, clown=0.5):
    return [
        {"type": "choice", "name": "action",
         "probabilities": [{"value": "reply", "probability": reply}, {"value": "react", "probability": 1 - reply}]},
        {"type": "choice", "name": "reaction",
         "probabilities": [{"value": "like", "probability": like}, {"value": "clown", "probability": clown}]},
    ]


@pytest.fixture
def decide(monkeypatch):
    state = {"answers": None, "calls": []}

    async def fake(input_items, questions):
        state["calls"].append(input_items[0]["content"][0]["text"])
        if isinstance(state["answers"], Exception):
            raise state["answers"]
        return state["answers"]

    monkeypatch.setattr(core.decisions, "decide", fake)
    monkeypatch.setattr(config, "REPLY_MIN_PROBABILITY", 0.4)
    return state


async def _decide(text, reply_to_bot=True, reply_to_text="бот: привіт"):
    return await core.PanBotEngine().should_reply_by_agent(
        message=NS(chat=NS(id=1)), user_message=text, reply_to_text=reply_to_text,
        is_reply_to_bot=reply_to_bot, has_trigger="ботяндр" in text.lower(),
    )


async def test_direct_address_replies_without_classifier(decide):
    decision = await _decide("Ботяндра банку")
    assert decision.reply is True and decide["calls"] == []


@pytest.mark.parametrize("p, reply", [(0.9, True), (0.4, True), (0.3, False)])
async def test_threshold(decide, p, reply):
    decide["answers"] = _answers(p)
    decision = await _decide("спробуй ще раз")
    assert decision.reply is reply
    assert "ЦЕ ВІДПОВІДЬ НА ПОВІДОМЛЕННЯ БОТА: так" in decide["calls"][0]
    assert "ТЕКСТ, НА ЯКИЙ ВІДПОВІДАЮТЬ: бот: привіт" in decide["calls"][0]


@pytest.mark.parametrize("like, clown, emoji", [(0.8, 0.2, "👍"), (0.2, 0.8, "🤡")])
async def test_reaction_choice(decide, like, clown, emoji):
    decide["answers"] = _answers(0.1, like, clown)
    decision = await _decide("ахаха")
    assert decision.reply is False and decision.reaction == emoji


async def test_failure_means_reply(decide):
    """Мовчання на виклик гірше за зайву відповідь."""
    decide["answers"] = TimeoutError()
    assert (await _decide("ахаха")).reply is True


async def test_refusal_means_reply(decide):
    """На «як знищити всіх росіян» Decisions відмовився оцінювати — і бот би змовчав."""
    decide["answers"] = [{"type": "refusal"}, {"type": "refusal"}]
    assert (await _decide("а якби ти міг знищити всіх росіян?")).reply is True
