"""Тести єдиної фабрики LLM.

Перевіряємо саме те, що раніше було розмазане по п'яти модулях: вибір
провайдера за chat_id і вибір моделі за призначенням.
"""
import pytest

import src.tools.config as config
from src.core import llm as llm_mod


@pytest.fixture(autouse=True)
def chat_routing(monkeypatch):
    monkeypatch.setattr(config, "OPENAI_CHAT_IDS", {111})
    monkeypatch.setattr(config, "GEMINI_CHAT_IDS", {222})
    monkeypatch.setattr(config, "OPENAI_API_KEY", "test-openai")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "test-gemini")
    monkeypatch.setattr(config, "OPENAI_MODEL_NAME", "gpt-test")
    monkeypatch.setattr(config, "GEMINI_MODEL_NAME", "gemini-test")
    monkeypatch.setattr(config, "REPLY_DECISION_OPENAI_MODEL_NAME", "")
    monkeypatch.setattr(config, "REPLY_DECISION_GEMINI_MODEL_NAME", "")
    monkeypatch.setattr(config, "TRAITS_MODEL_NAME", "traits-test")
    monkeypatch.setattr(config, "VOICE_GEMINI_MODEL_NAME", "")
    monkeypatch.setattr(config, "OPENAI_REASONING_EFFORT", "")


def test_chat_id_selects_openai():
    assert llm_mod.resolve_provider(111) == "openai"


def test_chat_id_selects_gemini():
    assert llm_mod.resolve_provider(222) == "gemini"


def test_unknown_chat_falls_back_to_available_key():
    assert llm_mod.resolve_provider(999) == "gemini"


def test_unknown_chat_falls_back_to_openai_without_gemini_key(monkeypatch):
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")
    assert llm_mod.resolve_provider(999) == "openai"


@pytest.mark.parametrize("chat_id", [111, 222, 999, None])
def test_traits_is_always_openai(chat_id):
    """Traits історично лише на OpenAI — налаштування чату його не перемикає."""
    assert llm_mod.resolve_provider(chat_id, "traits") == "openai"


@pytest.mark.parametrize("chat_id", [111, 222, 999, None])
def test_voice_is_always_gemini(chat_id):
    """Голосові розбирає Gemini навіть у чатах на OpenAI: Whisper не чує хропіння."""
    assert llm_mod.resolve_provider(chat_id, "voice") == "gemini"


def test_voice_model_falls_back_to_main_gemini_model():
    assert llm_mod.resolve_model_name("gemini", "voice") == "gemini-test"


def test_voice_uses_dedicated_model_when_set(monkeypatch):
    monkeypatch.setattr(config, "VOICE_GEMINI_MODEL_NAME", "gemini-lite-test")
    assert llm_mod.resolve_model_name("gemini", "voice") == "gemini-lite-test"


def test_decision_falls_back_to_main_model_when_unset():
    assert llm_mod.resolve_model_name("openai", "decision") == "gpt-test"
    assert llm_mod.resolve_model_name("gemini", "decision") == "gemini-test"


def test_decision_uses_dedicated_model_when_set(monkeypatch):
    monkeypatch.setattr(config, "REPLY_DECISION_OPENAI_MODEL_NAME", "gpt-mini-test")
    assert llm_mod.resolve_model_name("openai", "decision") == "gpt-mini-test"


def test_purpose_specific_models():
    assert llm_mod.resolve_model_name("openai", "traits") == "traits-test"
    assert llm_mod.resolve_model_name("openai", "summary") == "gpt-test"
    assert llm_mod.resolve_model_name("gemini", "summary") == "gemini-test"


def test_missing_key_raises_with_clear_message(monkeypatch):
    monkeypatch.setattr(config, "OPENAI_API_KEY", "")
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
        llm_mod.get_llm(purpose="traits")


def test_get_llm_builds_expected_client():
    from langchain_google_genai import ChatGoogleGenerativeAI
    from langchain_openai import ChatOpenAI

    assert isinstance(llm_mod.get_llm(111), ChatOpenAI)
    assert isinstance(llm_mod.get_llm(222), ChatGoogleGenerativeAI)


def test_explicit_provider_overrides_chat_routing():
    from langchain_openai import ChatOpenAI

    # Чат 222 налаштований на Gemini, але виклик не прив'язаний до чату.
    assert isinstance(llm_mod.get_llm(222, provider="openai"), ChatOpenAI)


def test_rules_use_cheap_model_with_low_reasoning(monkeypatch):
    monkeypatch.setattr(config, "RULES_OPENAI_MODEL_NAME", "nano-test")
    monkeypatch.setattr(config, "RULES_REASONING_EFFORT", "low")
    assert llm_mod.resolve_model_name("openai", "rules") == "nano-test"

    llm = llm_mod.get_llm(purpose="rules", provider="openai")
    assert llm.model_name == "nano-test"
    assert llm.reasoning_effort == "low"

    monkeypatch.setattr(config, "OPENAI_REASONING_EFFORT", "medium")
    chat = llm_mod.get_llm(purpose="chat", provider="openai")
    assert chat.reasoning_effort == "medium", "основна модель має своє значення"
    assert llm_mod.get_llm(purpose="rules", provider="openai").reasoning_effort == "low"


@pytest.mark.parametrize("purpose", ["chat", "agent", "decision", "summary", "traits"])
def test_openai_reasoning_effort_applies_to_every_purpose(monkeypatch, purpose):
    # gpt-6.2-sol не приймає «none», а без параметра міркує на «medium».
    monkeypatch.setattr(config, "OPENAI_REASONING_EFFORT", "low")
    assert llm_mod.get_llm(purpose=purpose, provider="openai").reasoning_effort == "low"


def test_empty_reasoning_effort_is_not_sent():
    # Для моделей без reasoning (gpt-4o) параметр узагалі не можна передавати.
    assert llm_mod.get_llm(purpose="chat", provider="openai").reasoning_effort is None


def test_traits_fall_back_to_main_model(monkeypatch):
    # Окремий дефолт gpt-5 вимкнули, і профілі тихо зламались.
    monkeypatch.setattr(config, "TRAITS_MODEL_NAME", "")
    assert llm_mod.resolve_model_name("openai", "traits") == "gpt-test"


def test_rules_model_falls_back_to_main_when_unset(monkeypatch):
    monkeypatch.setattr(config, "RULES_GEMINI_MODEL_NAME", "")
    assert llm_mod.resolve_model_name("gemini", "rules") == "gemini-test"
