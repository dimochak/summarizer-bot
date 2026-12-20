"""«Цифри дня»: форматування блоку (без БД)."""
from datetime import datetime
from types import SimpleNamespace

import src.tools.config as config
from src.daily_stats.digest import MIN_POSTS, format_day_stats
from src.daily_stats.stats import DayStats

CHAT = SimpleNamespace(id=-1001234567890, username=None)
SLOT = int(datetime(2026, 12, 19, 18, 10, tzinfo=config.KYIV).timestamp())


def _stats(**kw) -> DayStats:
    base = dict(
        posts=944,
        people=40,
        week_avg=1137.0,
        peak={"slot_utc": SLOT, "n": 43, "message_id": 501},
        talker={"user_id": 1, "n": 101},
        writer={"user_id": 1, "chars": 12297},
        favorite={"user_id": 2, "got": 192, "posts": 37},
        quality={"user_id": 3, "got": 85, "posts": 16},
        generous={"user_id": 4, "n": 323},
        magnet={"user_id": 5, "people": 23, "replies": 60},
        pair={"a": 6, "b": 7, "n": 22},
        dispute={"message_id": 777, "msgs": 36, "people": 12, "depth": 17, "preview": "а чого   ви\nвзагалі сперечаєтесь про далекоміри, якщо ніхто з вас нічого не міряє"},
        photos=98,
        bayans=3,
        bot_calls=24,
        bot_callers=10,
        names={1: "Петро", 2: "Оля", 3: "Іван", 4: "Марта", 5: "Тарас", 6: "Ніна", 7: "Богдан"},
    )
    base.update(kw)
    return DayStats(**base)


def test_full_block():
    text = format_day_stats(CHAT, _stats())
    assert text.startswith("<b>📊 Цифри дня</b>\n💬 944 повідомлення від 40 людей (−17% до тижня)")
    assert '🔥 Пік: <a href="https://t.me/c/1234567890/501">18:10</a> — 43 за 10 хв' in text
    assert "🗣 Балакун і Лев Толстой: Петро — 101 повідомлення, 12.3k символів" in text
    assert "📜" not in text, "одна людина — один рядок"
    assert "❤️ Улюбленець публіки: Оля — 192 реакції" in text
    assert "💎 Якість, а не кількість: Іван — 5.3 реакції на пост" in text
    assert "🤲 Щедра душа: Марта — 323 реакції іншим" in text
    assert "🧲 Магніт реплаїв: Тарас — відповідали 23 людини" in text
    assert "👯 Парочка дня: Ніна × Богдан — 22 репліки" in text
    assert "♻️ Баянів: 3 з 98 фото" in text
    assert "🤖 Ботяндру смикали 24 рази (10 людей)" in text


def test_dispute_preview_is_squashed_and_trimmed():
    text = format_day_stats(CHAT, _stats())
    line = next(x for x in text.split("\n") if x.startswith("⚔️"))
    assert "«а чого ви взагалі сперечаєтесь" in line
    assert "…»" in line and "міряє" not in line
    assert "36 повідомлень, 12 учасників" in line
    assert 'href="https://t.me/c/1234567890/777"' in line


def test_quiet_day_has_no_block():
    assert format_day_stats(CHAT, _stats(posts=MIN_POSTS - 1)) == ""


def test_names_are_escaped_and_never_mentions():
    text = format_day_stats(CHAT, _stats(names={1: "<b>Хакер</b>", 2: "Оля"}))
    assert "&lt;b&gt;Хакер&lt;/b&gt;" in text
    assert "@" not in text


def test_nominee_without_known_name_is_skipped():
    text = format_day_stats(CHAT, _stats(names={}))
    for label in ("Балакун", "Улюбленець", "Щедра душа", "Магніт", "Парочка"):
        assert label not in text
    assert "💬 944" in text, "загальні цифри лишаються"


def test_quality_hidden_when_it_is_the_favorite():
    st = _stats(quality={"user_id": 2, "got": 192, "posts": 37})
    assert "Якість" not in format_day_stats(CHAT, st)


def test_small_pair_and_dispute_are_noise():
    st = _stats(pair={"a": 6, "b": 7, "n": 4}, dispute={"message_id": 1, "msgs": 9, "people": 3, "depth": 4, "preview": "x"})
    text = format_day_stats(CHAT, st)
    assert "Парочка" not in text and "Суперечка" not in text


def test_record_and_usual_day():
    assert "🏆 Рекорд за 30 днів!" in format_day_stats(CHAT, _stats(record=True))
    assert "— як зазвичай" in format_day_stats(CHAT, _stats(week_avg=944.0))


def test_no_bayans_and_rules():
    text = format_day_stats(CHAT, _stats(bayans=0, rule_fires=2))
    assert "♻️ Жодного баяна на 98 фото" in text
    assert "правила спрацювали 2 рази" in text


def test_no_bot_line_without_calls():
    assert "Ботяндру" not in format_day_stats(CHAT, _stats(bot_calls=0, bot_callers=0))


def test_talker_and_writer_differ():
    text = format_day_stats(CHAT, _stats(writer={"user_id": 2, "chars": 900}))
    assert "🗣 Балакун: Петро — 101 повідомлення" in text
    assert "📜 Лев Толстой: Оля — 900 символів" in text


def test_dispute_without_meaningful_preview_is_just_a_link():
    st = _stats(dispute={"message_id": 777, "msgs": 36, "people": 12, "depth": 17, "preview": "Source ✤ Via"})
    line = next(x for x in format_day_stats(CHAT, st).split("\n") if x.startswith("⚔️"))
    assert '">тут</a>' in line and "Source" not in line
