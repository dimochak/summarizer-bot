"""Профіль співрозмовника в промпті: дані з helpers, правила — у context.j2."""
import pytest

import src.panbot.helpers as helpers
from src.panbot.prompts.factory import render_context, render_human, render_static

PROFILE = {
    "summary": "Дотепна учасниця, пише коротко",
    "topics": [{"name": "подорожі"}, {"name": "кулінарія"}],
    "tone": {"friendliness": 0.75, "sarcasm": 0.88, "toxicity": 0.25},
    "style": {"verbosity": 0.35, "emoji_usage": 0.86},
}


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


def _system(**overrides) -> str:
    """Усі інструкції моделі разом: незмінна частина й змінна."""
    static, context, _ = _prompt(**overrides)
    return static + "\n" + context


def test_block_renders_readable_scores(monkeypatch):
    monkeypatch.setattr(helpers, "get_user_traits", lambda uid: PROFILE)
    block = helpers.get_traits_block(1)
    assert "Опис: Дотепна учасниця" in block
    assert "Теми: подорожі, кулінарія" in block
    assert "сарказм 0.88" in block and "емодзі 0.86" in block


@pytest.mark.parametrize("profile", [None, {"summary": "", "tone": {"friendliness": 0}}])
def test_empty_profile_is_not_shown(monkeypatch, profile):
    # Нулі заглушки модель читала б як «недружній, без гумору».
    monkeypatch.setattr(helpers, "get_user_traits", lambda uid: profile)
    assert helpers.get_traits_block(1) == ""


def test_rules_appear_only_with_profile():
    assert "ЯК ВРАХОВУВАТИ ПРОФІЛЬ" not in _system()
    system = _system(traits_block="Опис: x")
    assert "ЯК ВРАХОВУВАТИ ПРОФІЛЬ" in system
    assert "Опис: x" in system
    assert "Токсичність людини НЕ віддзеркалюй" in system


def test_sharpness_rules_skip_creator():
    """Творцю сарказм заборонений — гостроту за профілем не вмикаємо."""
    system = _system(traits_block="Опис: x", is_creator=True)
    assert "Гострота:" not in system
    assert "Емодзі:" in system, "довжина й емодзі лишаються"


@pytest.mark.parametrize("custom_role", ["", "помічник"])
def test_sharpness_by_profile_is_default_even_with_custom_role(custom_role):
    """Гострі підколки за профілем — за замовчуванням, і з кастомною роллю теж."""
    system = _system(traits_block="Опис: x", custom_role=custom_role)
    assert "Гострота: сарказм понад 0.7" in system
    assert "Токсичність людини НЕ віддзеркалюй" in system
    assert "ВИКЛЮЧНО цією роллю" not in system


@pytest.mark.parametrize("custom_role", ["", "помічник"])
def test_bot_speaks_about_itself_in_masculine(custom_role):
    """Ім'я «Ботяндра» тягнуло в жіночий рід, а «пан бот» — у чоловічий; рід
    стрибав від відповіді до відповіді й підлаштовувався під співрозмовника."""
    system = _system(custom_role=custom_role)
    assert "Ти чоловічого роду" in system
