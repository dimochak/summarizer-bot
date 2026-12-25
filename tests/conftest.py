"""Спільна підготовка тестового оточення.

Головне тут — тести не повинні залежати ні від `.env`, ні від живої Postgres.
Обидві залежності раніше робили набір тестів незапускабельним у CI.
"""
import os

import pytest

# Має бути виставлено ДО імпорту src.tools.config, який читає os.environ на рівні модуля.
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
os.environ.setdefault("GEMINI_API_KEY", "test-gemini-key")
os.environ.setdefault("OPENAI_API_KEY", "test-openai-key")
os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost:5432/test")
os.environ.setdefault("LOG_FILENAME", "/dev/null")


@pytest.fixture(autouse=True)
def no_real_db(request, monkeypatch):
    """Будь-яка спроба відкрити справжнє з'єднання — це помилка тесту.

    Без цього незамокані виклики БД падали з ConnectionRefused, і причину
    доводилось шукати в трейсбеку psycopg замість імені незамоканої функції.
    """
    if "integration" in request.keywords:
        yield None  # інтеграційні тести ходять у справжню БД свідомо
        return

    import src.tools.db as db_mod

    def _forbidden(*args, **kwargs):
        raise RuntimeError(
            "Тест спробував відкрити справжнє з'єднання з БД. "
            "Замокай потрібну функцію з src.tools.db."
        )

    monkeypatch.setattr(db_mod, "db", _forbidden)
    # Модулі, що імпортують `db` напряму, тримають власне посилання на нього.
    # Без підміни тут вони йшли в справжній пул і чекали 5 с тайм-ауту.
    import src.panbot.history.manager as history_mod
    monkeypatch.setattr(history_mod, "db", _forbidden)
    yield _forbidden


@pytest.fixture(autouse=True)
def no_real_llm(monkeypatch):
    """Жоден тест не повинен ходити в справжній LLM.

    Раніше test_father_sets_custom_role мовчки робив реальний HTTP-запит, бо його
    повідомлення не збігалося з тригером у коді і виконання провалювалось у генерацію.

    Блокуємо саме генерацію, а не конструктор: створення клієнта мережу не чіпає,
    і тести самої фабрики мають право його створювати.
    """
    from langchain_google_genai import ChatGoogleGenerativeAI
    from langchain_openai import ChatOpenAI

    def _forbidden(*args, **kwargs):
        raise RuntimeError(
            "Тест спробував викликати справжній LLM. Замокай виклик на рівні "
            "PanBotEngine/споживача або підстав фейковий клієнт."
        )

    for client in (ChatOpenAI, ChatGoogleGenerativeAI):
        for method in ("_generate", "_agenerate", "_stream", "_astream"):
            if hasattr(client, method):
                monkeypatch.setattr(client, method, _forbidden)


@pytest.fixture(autouse=True)
def no_real_decisions(monkeypatch):
    """Decisions API у тестах недоступний: кожен фільтр має відпрацювати свій запасний шлях.

    Тести, яким потрібна конкретна відповідь фільтра, підміняють decide самі."""
    import src.core.decisions as decisions_mod

    async def _unavailable(*args, **kwargs):
        raise RuntimeError("Decisions API у тестах вимкнений — замокай decide")

    monkeypatch.setattr(decisions_mod, "decide", _unavailable)


@pytest.fixture(autouse=True)
def fresh_frozen_history():
    """Межі замороженої історії живуть у пам'яті процесу — між тестами не тягнемо."""
    import src.panbot.history.manager as history_mod

    history_mod._frozen.clear()
    yield
    history_mod._frozen.clear()
