"""Тести щомісячного оновлення профілів користувачів.

Раніше traits оновлювались лише ручним запуском backfill_traits.py, тож
get_traits_block читав те, що колись залишив разовий прогін.
"""
import pytest

import src.tools.config as config
import src.traits.compose_traits as traits_mod

NOW = 1_700_000_000


@pytest.fixture(autouse=True)
def traits_config(monkeypatch):
    monkeypatch.setattr(config, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(config, "TRAITS_REFRESH_DAYS", 30)
    monkeypatch.setattr(config, "TRAITS_REFRESH_BATCH", 50)
    monkeypatch.setattr(config, "TRAITS_REFRESH_CONCURRENCY", 3)


async def test_refreshes_only_stale_users(monkeypatch):
    seen_cutoff = []

    def mock_stale(cutoff_ts, limit):
        seen_cutoff.append((cutoff_ts, limit))
        return [1, 2, 3]

    refreshed = []

    async def mock_refresh(uid, lang="uk"):
        refreshed.append(uid)
        return {}

    monkeypatch.setattr(traits_mod, "get_user_ids_with_stale_traits", mock_stale)
    monkeypatch.setattr(traits_mod, "refresh_user_traits_from_messages_llm", mock_refresh)

    count = await traits_mod.refresh_stale_user_traits(now_ts=NOW)

    assert count == 3
    assert sorted(refreshed) == [1, 2, 3]
    # Поріг — рівно 30 діб назад від «зараз»
    assert seen_cutoff == [(NOW - 30 * 86400, 50)]


async def test_no_stale_users_is_a_noop(monkeypatch):
    monkeypatch.setattr(traits_mod, "get_user_ids_with_stale_traits", lambda c, limit: [])

    async def fail(*args, **kwargs):
        raise AssertionError("не мало викликатись")

    monkeypatch.setattr(traits_mod, "refresh_user_traits_from_messages_llm", fail)

    assert await traits_mod.refresh_stale_user_traits(now_ts=NOW) == 0


async def test_one_failure_does_not_abort_the_batch(monkeypatch):
    monkeypatch.setattr(
        traits_mod, "get_user_ids_with_stale_traits", lambda c, limit: [1, 2, 3]
    )

    async def mock_refresh(uid, lang="uk"):
        if uid == 2:
            raise RuntimeError("LLM впав")
        return {}

    monkeypatch.setattr(traits_mod, "refresh_user_traits_from_messages_llm", mock_refresh)

    # Двоє інших мають оновитись попри збій на одному
    assert await traits_mod.refresh_stale_user_traits(now_ts=NOW) == 2


async def test_skipped_without_openai_key(monkeypatch):
    monkeypatch.setattr(config, "OPENAI_API_KEY", "")

    def fail(*args, **kwargs):
        raise AssertionError("не мало ходити в БД")

    monkeypatch.setattr(traits_mod, "get_user_ids_with_stale_traits", fail)

    assert await traits_mod.refresh_stale_user_traits(now_ts=NOW) == 0


async def test_batch_size_is_respected(monkeypatch):
    monkeypatch.setattr(config, "TRAITS_REFRESH_BATCH", 7)
    captured = []

    def mock_stale(cutoff_ts, limit):
        captured.append(limit)
        return []

    monkeypatch.setattr(traits_mod, "get_user_ids_with_stale_traits", mock_stale)
    await traits_mod.refresh_stale_user_traits(now_ts=NOW)

    assert captured == [7]


async def test_llm_failure_keeps_existing_profile(monkeypatch):
    """Падіння моделі не повинне затирати профіль порожнім зі свіжою датою:
    інакше людина місяць лишається без профілю і без повторної спроби."""
    monkeypatch.setattr(traits_mod, "_get_last_user_messages", lambda uid, limit: [
        {"chat_id": 1, "message_id": 1, "ts_utc": NOW, "username": "u", "full_name": "Петро", "text": "привіт"},
    ])
    upserts = []
    monkeypatch.setattr(traits_mod, "upsert_user_traits", lambda *a: upserts.append(a))

    class Broken:
        async def ainvoke(self, messages):
            raise RuntimeError("model_not_found")

    monkeypatch.setattr(traits_mod, "get_structured_llm", lambda *a, **k: Broken())

    with pytest.raises(RuntimeError):
        await traits_mod.refresh_user_traits_from_messages_llm(42)
    assert upserts == []


async def test_llm_failure_is_not_counted_and_retried_next_day(monkeypatch):
    monkeypatch.setattr(traits_mod, "get_user_ids_with_stale_traits", lambda c, limit: [42])

    async def broken(uid, lang="uk"):
        raise RuntimeError("model_not_found")

    monkeypatch.setattr(traits_mod, "refresh_user_traits_from_messages_llm", broken)
    assert await traits_mod.refresh_stale_user_traits(now_ts=NOW) == 0
