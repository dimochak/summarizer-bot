"""Бот розповідає про себе лише те, що справді працює в цьому чаті."""
import pytest

import src.panbot.capabilities as caps
import src.tools.config as config
from src.panbot.prompts.factory import render_context, render_human, render_static

CHAT = -100500


@pytest.fixture
def bare_chat(monkeypatch):
    """Чат PanBot без агента, голосових, тривог і дайджесту."""
    for name in ("AGENT_CHAT_IDS", "ALLOWED_CHAT_IDS", "VOICE_CHAT_IDS", "ALERTS_CHAT_IDS"):
        monkeypatch.setattr(config, name, set())
    monkeypatch.setattr(config, "PANBOT_CHAT_IDS", {CHAT})
    monkeypatch.setattr(caps, "RULES", [])
    monkeypatch.setattr(caps, "MENTION_RULES", [])


def test_basics_always_listed(bare_chat):
    text = caps.describe_capabilities(CHAT)
    assert "ботяндрік" in text and str(config.MESSAGES_PER_USER) in text
    assert "save" in text
    assert "картинки" in text
    assert "баян" not in text, "пошук баянів боту в списку можливостей не згадуємо"
    for absent in ("Погода", "інтернеті", "голосові", "тривоги", "/summary_now", "гіфкою"):
        assert absent not in text, f"«{absent}» не увімкнено в цьому чаті — не обіцяємо"


def test_chat_specific_features_appear_when_enabled(bare_chat, monkeypatch):
    for name in ("AGENT_CHAT_IDS", "ALLOWED_CHAT_IDS", "VOICE_CHAT_IDS", "ALERTS_CHAT_IDS"):
        monkeypatch.setattr(config, name, {CHAT})
    monkeypatch.setattr(config, "ALERTS_REGION_NAME", "м. Київ")
    monkeypatch.setattr(config, "AGENT_WEB_SEARCH", True)
    monkeypatch.setattr(caps, "resolve_provider", lambda chat_id, purpose: "openai")

    text = caps.describe_capabilities(CHAT)
    for present in ("Погода", "інтернеті", "голосові", "тривоги (м. Київ)", "/summary_now",
                    "/summary_last_day"):
        assert present in text


def test_web_search_only_with_openai(bare_chat, monkeypatch):
    monkeypatch.setattr(config, "AGENT_CHAT_IDS", {CHAT})
    monkeypatch.setattr(config, "AGENT_WEB_SEARCH", True)
    monkeypatch.setattr(caps, "resolve_provider", lambda chat_id, purpose: "gemini")
    assert "інтернеті" not in caps.describe_capabilities(CHAT)


def _prompt(**overrides) -> tuple[str, str, str]:
    """(незмінна частина, змінна частина, поточне повідомлення) — як їх бачить модель."""
    v = {"quoted_block": "", "traits_block": "", "custom_role": "", "is_creator": False,
         "facts_block": "", "capabilities": "- вмію щось", "user_name": "Микола",
         "user_message": "привіт", "has_image": False, "image_from_reply": False,
         "rule_block": "", **overrides}
    static = render_static(v["custom_role"], v["capabilities"])
    context = render_context(is_creator=v["is_creator"], custom_role=v["custom_role"],
                             rule_block=v["rule_block"], facts_block=v["facts_block"],
                             quoted_block=v["quoted_block"], traits_block=v["traits_block"])
    human = render_human(v["user_name"], v["user_message"], v["has_image"], v["image_from_reply"])
    return static, context, human


@pytest.mark.parametrize("custom_role", ["", "помічник"])
def test_identity_and_capabilities_in_prompt_even_with_custom_role(custom_role):
    """Кастомна роль змінює стиль, але не те, хто бот і що він уміє."""
    system = _prompt(custom_role=custom_role)[0]
    assert "Тебе звуть Ботяндра" in system
    assert "передай X" in system, "пряма заборона ролі посередника"
    assert "- вмію щось" in system


def test_current_message_addressed_to_bot_directly():
    human = _prompt()[2]
    assert human.startswith("Тобі пише Микола")
    assert "Користувач Микола написав" not in human


@pytest.mark.parametrize("custom_role", ["", "помічник"])
def test_short_answers_by_default_even_with_custom_role(custom_role):
    """За місяць медіана відповіді — 313 символів, кожна десята довша за 950,
    а люди самі дописували «одним словом» і «без зайвих слів»."""
    system = _prompt(custom_role=custom_role)[0]
    assert "1–3 реченнями" in system
    assert "дотримуйся його точно" in system, "формат від користувача має пріоритет"


def test_sources_rule_only_when_there_are_facts():
    without = "\n".join(_prompt()[:2])
    with_facts = "\n".join(_prompt(facts_block="НБУ продав $1,46 млрд. https://bank.gov.ua/x")[:2])
    assert "найвагоміші посилання" not in without
    assert "найвагоміші посилання" in with_facts
    assert "https://bank.gov.ua/x" in with_facts


def test_facts_agent_treats_world_questions_as_web_search():
    """«Нагадай, які були проблеми з Кримським мостом» агент шукав у чаті."""
    from src.agent.graph import FACTS_SYSTEM_PROMPT

    assert "«нагадай»" in FACTS_SYSTEM_PROMPT
    assert "першоджерела" in FACTS_SYSTEM_PROMPT


@pytest.mark.parametrize("per_user, per_chat, needle", [
    (2, 2, "Ліміт — 2 на весь чат на день"),
    (2, 15, "Ліміт — 2 на людину і 15 на весь чат"),
])
def test_image_limits_wording(monkeypatch, per_user, per_chat, needle):
    """Жорсткий ліміт на чат: особистий тоді нічого не додає — і не згадується."""
    monkeypatch.setattr(config, "IMAGE_DAILY_LIMIT", per_user)
    monkeypatch.setattr(config, "IMAGE_CHAT_DAILY_LIMIT", per_chat)
    text = caps._image_limits()
    assert needle in text
    if per_chat <= per_user:
        assert "на людину" not in text


def test_default_chat_image_limit_is_two():
    assert config.IMAGE_CHAT_DAILY_LIMIT == 2
