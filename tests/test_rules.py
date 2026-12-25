"""Правила автономних реакцій: команди з чату й дешевий фільтр."""
from types import SimpleNamespace
from typing import get_args

import pytest
from telegram.constants import ReactionEmoji

import src.tools.config as config
import src.rules.commands as commands
import src.rules.matcher as matcher
from src.rules.models import ParsedRule, Reaction, Target

CREATOR = commands.CREATOR_USER_ID
CHAT = -100900
DAY = "2026-12-13"
NOW = 1_800_000_000


def test_reactions_are_allowed_by_telegram():
    allowed = {e.value for e in ReactionEmoji}
    assert set(get_args(Reaction)) <= allowed


# --- розпізнавання команд ---

@pytest.mark.parametrize("text", [
    "ботяндра, нове правило: троль Женю, коли він згадує зайку",
    "Ботяндра нове правило — ставь 🤡 на рекламу",
    "пан бот, додай правило: хвали Олю за кожен рецепт",
    "ботяндра, запамʼятай правило: …",
])
def test_create_command(text):
    assert commands.CREATE_PATTERN.match(text)


@pytest.mark.parametrize("text", [
    "ботяндра, правила", "Ботяндра, які в тебе правила?", "ботяндра покажи правила",
])
def test_list_command(text):
    assert commands.LIST_PATTERN.match(text)


@pytest.mark.parametrize("text, rule_id", [
    ("ботяндра, видали правило 3", "3"), ("Ботяндра, прибери правило #12", "12"),
])
def test_delete_command(text, rule_id):
    assert commands.DELETE_PATTERN.match(text).group("id") == rule_id


@pytest.mark.parametrize("text", [
    "ботяндра, які правила дорожнього руху в Польщі?",
    "у нас у чаті такі правила, що аж страшно",
    "ботяндра, що скажеш про нове правило НБУ?",
])
def test_ordinary_messages_are_not_commands(text):
    assert not commands.is_rule_command(text)


class Msg:
    def __init__(self, text, user_id=CREATOR, full_name="Дмитро"):
        self.text = text
        self.caption = None
        self.from_user = SimpleNamespace(id=user_id, full_name=full_name, is_bot=False)
        self.chat = SimpleNamespace(id=CHAT)
        self.message_id = 50
        self.replies = []
        self.reactions = []

    async def reply_text(self, text, **kwargs):
        self.replies.append(text)
        return SimpleNamespace(message_id=51)

    async def set_reaction(self, emoji):
        self.reactions.append(emoji)


async def test_only_creator_manages_rules(monkeypatch):
    async def must_not_parse(*a, **k):
        raise AssertionError("правило від не-Творця не розбираємо")

    monkeypatch.setattr(commands, "parse_rule", must_not_parse)
    msg = Msg("ботяндра, нове правило: троль Петра", user_id=42)
    assert await commands.handle_rule_command(msg) is True
    assert msg.replies == ["Правила мені задає лише Творець."]


async def test_non_command_is_passed_through():
    assert await commands.handle_rule_command(Msg("ботяндра, як справи?")) is False


@pytest.fixture
def fake_db(monkeypatch):
    state = {"added": [], "deactivated": []}

    async def fake_db_call(func, *args, **kwargs):
        name = func.__name__
        if name == "add_rule":
            state["added"].append(args)
            return 7
        if name == "deactivate_rule":
            state["deactivated"].append(args)
            return args[1] == 7
        if name == "get_active_rules":
            return state.get("rules", [])
        return None

    monkeypatch.setattr(commands, "db_call", fake_db_call)
    return state


def _parsed(**kw):
    base = dict(understood=True, condition="Євген згадує зайку в контексті Дмитра та Ірини",
                targets=[Target(name="Женя", user_id=11)], action="reply",
                instruction="лагідно потроль")
    return ParsedRule(**{**base, **kw})


PEOPLE = {11: {"full_name": "Євген К", "username": None}, 12: {"full_name": None, "username": "dasha"}}


async def test_rule_is_saved_with_limits(monkeypatch, fake_db):
    async def parse(chat_id, author, text, tags):
        assert author == "Дмитро" and tags == []
        return _parsed(targets=[Target(name="Женя", user_id=11),
                                Target(name="Даша", user_id=12)]), PEOPLE

    monkeypatch.setattr(commands, "parse_rule", parse)
    msg = Msg("ботяндра, нове правило: троль Женю і Дашу за зайку")
    assert await commands.handle_rule_command(msg)

    (args,) = fake_db["added"]
    assert args[0] == CHAT and args[1] == CREATOR
    assert args[4] == "Євген згадує зайку в контексті Дмитра та Ірини"
    assert args[8] == [11, 12] and args[9] == "Євген К, @dasha"
    assert args[10] == config.RULE_COOLDOWN_SECONDS and args[11] == config.RULE_DAILY_LIMIT
    assert msg.replies[0].startswith("Записав правило #7")
    assert "Євген К, @dasha" in msg.replies[0]


@pytest.mark.parametrize("parsed, expected", [
    (_parsed(understood=False, problem="не знайшов Женю серед учасників"), "не знайшов Женю"),
    (_parsed(targets=[Target(name="Саша", user_id=None)]), "не знайшов серед учасників чату — Саша"),
    (_parsed(targets=[Target(name="Женя", user_id=11), Target(name="Петро", user_id=999)]),
     "— Петро"),
    (_parsed(action="reaction", reaction=None), "яку реакцію"),
])
async def test_rule_is_not_saved_when_unclear(monkeypatch, fake_db, parsed, expected):
    async def parse(*a):
        return parsed, PEOPLE

    monkeypatch.setattr(commands, "parse_rule", parse)
    msg = Msg("ботяндра, нове правило: щось")
    await commands.handle_rule_command(msg)
    assert fake_db["added"] == []
    assert expected in msg.replies[0]


# --- теги в правилі ---

class TaggedMsg(Msg):
    def __init__(self, text, entities):
        super().__init__(text)
        self._entities = entities

    def parse_entities(self, types):
        return {e: t for e, t in self._entities if e.type in types}


async def test_tags_resolve_to_exact_users(monkeypatch):
    """Тег без юзернейма в тексті — просто імʼя; id беремо з самого тегу."""
    from telegram import MessageEntity, User

    zhenya = User(id=11, first_name="Женя", is_bot=False)
    text_mention = MessageEntity(MessageEntity.TEXT_MENTION, 22, 4, user=zhenya)
    mention = MessageEntity(MessageEntity.MENTION, 29, 6)
    msg = TaggedMsg("ботяндра, нове правило: троль Женю і @dasha",
                    [(text_mention, "Женю"), (mention, "@dasha")])

    async def fake_db_call(func, *args):
        assert func.__name__ == "find_user_by_username" and args == (CHAT, "dasha")
        return {"user_id": 12, "full_name": "Дарʼя", "username": "dasha", "messages_count": 3}

    monkeypatch.setattr(commands, "db_call", fake_db_call)
    tags = await commands.resolve_tags(msg)
    assert [(t["tag"], t["user_id"]) for t in tags] == [("Женю", 11), ("@dasha", 12)]


async def test_tagged_inactive_user_is_accepted(monkeypatch):
    """Тегнута людина могла давно не писати — правило все одно приймаємо."""
    seen = {}

    async def fake_db_call(func, *args):
        return []  # активних учасників немає

    class FakeLLM:
        async def ainvoke(self, prompt):
            seen["prompt"] = prompt
            return _parsed()

    monkeypatch.setattr(commands, "db_call", fake_db_call)
    monkeypatch.setattr(commands, "get_structured_llm", lambda *a, **k: FakeLLM())
    tag = {"tag": "Женю", "user_id": 11, "full_name": "Женя", "username": None,
           "messages_count": 0}
    _, people = await commands.parse_rule(CHAT, "Дмитро", "троль Женю", [tag])
    assert 11 in people
    assert "«Женю» → user_id 11" in seen["prompt"]


async def test_delete_and_list(fake_db):
    msg = Msg("ботяндра, видали правило 7")
    await commands.handle_rule_command(msg)
    assert msg.replies == ["Правило #7 видалив."]

    msg = Msg("ботяндра, видали правило 8")
    await commands.handle_rule_command(msg)
    assert msg.replies == ["Правила #8 тут немає."]

    fake_db["rules"] = [{"id": 7, "condition": "умова", "target_names": "Євген К",
                         "action": "reaction", "reaction": "🤡", "instruction": ""}]
    msg = Msg("ботяндра, правила")
    await commands.handle_rule_command(msg)
    assert "#7 — умова" in msg.replies[0] and "реакція 🤡" in msg.replies[0]


# --- дешевий відсів без LLM ---

def rule(**kw):
    base = dict(id=1, condition="умова", action="reply", instruction="", reaction=None,
                user_ids=[], target_names="", cooldown_seconds=3600, daily_limit=5,
                last_fired_utc=0, fired_day="", fired_count=0)
    return {**base, **kw}


def test_rule_for_specific_people_skips_others():
    rules = [rule(id=1, user_ids=[11, 12]), rule(id=2)]
    assert [r["id"] for r in matcher.candidate_rules(rules, 42, NOW, DAY)] == [2]
    assert [r["id"] for r in matcher.candidate_rules(rules, 11, NOW, DAY)] == [1, 2]


def test_cooldown_and_daily_limit_skip_rule():
    rules = [
        rule(id=1, last_fired_utc=NOW - 100),
        rule(id=2, fired_day=DAY, fired_count=5),
        rule(id=3, fired_day="2026-12-12", fired_count=5, last_fired_utc=NOW - 4000),
    ]
    assert [r["id"] for r in matcher.candidate_rules(rules, 1, NOW, DAY)] == [3]


def answer(chosen, p):
    """Відповідь Decisions API на запитання-вибір."""
    other = "none" if chosen != "none" else "rule_3"
    return {"type": "choice", "name": "rule", "choice": chosen, "confidence": p,
            "probabilities": [{"value": chosen, "probability": p},
                              {"value": other, "probability": round(1 - p, 2)}]}


@pytest.fixture
def check_env(monkeypatch):
    state = {"llm_calls": 0, "claimed": [], "rules": [rule(id=3, user_ids=[11])],
             "match": answer("rule_3", 0.9), "acted": []}

    async def fake_db_call(func, *args, **kwargs):
        name = func.__name__
        if name == "get_active_rules":
            return state["rules"]
        if name == "get_last_messages":
            return [{"message_id": 49, "text": "привіт", "user_id": 5, "full_name": "Оля",
                     "username": None}]
        if name == "claim_rule_fire":
            state["claimed"].append(args[0])
            return True
        return None

    async def fake_decide(input_items, questions):
        state["llm_calls"] += 1
        state["prompt"] = input_items[0]["content"][0]["text"]
        state["question"] = questions[0]
        if isinstance(state["match"], Exception):
            raise state["match"]
        return [state["match"]]

    async def fake_act(message, r):
        state["acted"].append(r["id"])

    monkeypatch.setattr(matcher, "db_call", fake_db_call)
    monkeypatch.setattr(matcher.decisions, "decide", fake_decide)
    monkeypatch.setattr(matcher, "_act", fake_act)
    matcher._checks.clear()
    return state


async def test_no_candidates_means_no_llm_call(check_env):
    await matcher.check_rules(Msg("Дімон, коли зайка?", user_id=42))
    assert check_env["llm_calls"] == 0 and check_env["acted"] == []


async def test_match_fires_rule(check_env):
    await matcher.check_rules(Msg("Дімон, коли зайка?", user_id=11, full_name="Євген"))
    assert check_env["llm_calls"] == 1
    assert "Євген: Дімон, коли зайка?" in check_env["prompt"] and "Оля: привіт" in check_env["prompt"]
    choices = check_env["question"]["choices"]
    assert choices[0]["value"] == "rule_3" and choices[0]["description"] == "умова"
    assert choices[-1]["value"] == "none", "завжди є варіант «жодне»"
    assert check_env["claimed"] == [3] and check_env["acted"] == [3]


async def test_model_answer_outside_candidates_is_ignored(check_env):
    check_env["match"] = answer("rule_99", 0.95)
    await matcher.check_rules(Msg("щось", user_id=11))
    assert check_env["acted"] == [] and check_env["claimed"] == []


async def test_no_match_no_action(check_env):
    check_env["match"] = answer("none", 0.9)
    await matcher.check_rules(Msg("купив зайку-кролика", user_id=11))
    assert check_env["acted"] == []


async def test_daily_check_ceiling(check_env, monkeypatch):
    """Аварійна стеля: після неї дешеву модель більше не кличемо."""
    monkeypatch.setattr(config, "RULES_MAX_CHECKS_PER_DAY", 2)
    check_env["match"] = answer("none", 0.9)
    for _ in range(5):
        await matcher.check_rules(Msg("щось там", user_id=11))
    assert check_env["llm_calls"] == 2


async def test_bots_and_short_messages_are_skipped(check_env):
    bot = Msg("довге повідомлення", user_id=11)
    bot.from_user.is_bot = True
    await matcher.check_rules(bot)
    await matcher.check_rules(Msg("ок", user_id=11))
    assert check_env["llm_calls"] == 0


async def test_reaction_rule_sets_emoji(monkeypatch):
    msg = Msg("щось")
    await matcher._act(msg, rule(action="reaction", reaction="🤡"))
    assert msg.reactions == ["🤡"] and msg.replies == []


async def test_low_probability_rule_does_not_fire(check_env, monkeypatch):
    """Правило малоймовірне — не смикаємо людей."""
    monkeypatch.setattr(config, "RULES_MIN_PROBABILITY", 0.35)
    check_env["match"] = answer("rule_3", 0.3)
    await matcher.check_rules(Msg("Дімон, коли зайка?", user_id=11))
    assert check_env["acted"] == [] and check_env["claimed"] == []


async def test_decisions_failure_is_silent(check_env):
    check_env["match"] = RuntimeError("decisions down")
    await matcher.check_rules(Msg("Дімон, коли зайка?", user_id=11))
    assert check_env["acted"] == []


async def test_borderline_rule_fires_even_if_none_is_slightly_higher(check_env, monkeypatch):
    """Як реальне «а чий чоловік @…?»: правило 0.39, «жодне» 0.46 — спрацювало."""
    monkeypatch.setattr(config, "RULES_MIN_PROBABILITY", 0.35)
    check_env["match"] = {"type": "choice", "name": "rule", "choice": "none", "confidence": 0.46,
                          "probabilities": [{"value": "rule_3", "probability": 0.39},
                                            {"value": "none", "probability": 0.46}]}
    await matcher.check_rules(Msg("А чий чоловік @someone ?", user_id=11))
    assert check_env["acted"] == [3]
