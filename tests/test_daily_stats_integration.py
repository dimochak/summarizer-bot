"""«Цифри дня»: SQL на справжній Postgres, синтетичний чат.

Запуск:
    XXL_TEST_DATABASE_URL=postgresql://... uv run pytest -m integration
"""
import os
from datetime import datetime, timedelta

import pytest

import src.tools.config as config

CHAT = 999998
BOT = 9999
ANON_ADMIN = 1087968824
# Синтетичні люди.
OLYA, PETRO, IVAN, MARTA = 9001, 9002, 9003, 9004
DAY = datetime(2026, 12, 19, tzinfo=config.KYIV)
START, END = int(DAY.timestamp()), int((DAY + timedelta(days=1)).timestamp())

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.getenv("XXL_TEST_DATABASE_URL"),
        reason="XXL_TEST_DATABASE_URL не заданий — інтеграційний тест пропущено",
    ),
]

TABLES = ("messages", "chat_posts", "message_reactions", "photo_messages", "panbot_limits", "bot_rules")


@pytest.fixture
def live_db(monkeypatch):
    monkeypatch.setattr(config, "DATABASE_URL", os.environ["XXL_TEST_DATABASE_URL"])
    from src.tools.db import db, init_db

    init_db()

    def wipe():
        with db() as conn, conn.cursor() as cur:
            for t in TABLES:
                cur.execute(f"DELETE FROM {t} WHERE chat_id = %s", (CHAT,))

    wipe()
    yield db
    wipe()


NAMES = {OLYA: "Оля", PETRO: "Петро", IVAN: "Іван", MARTA: "Марта", BOT: "PanBot", ANON_ADMIN: "Group"}


def _seed(cur):
    mid = iter(range(1, 10_000))

    def post(user, at, text=None, reply_to=None, kind="text"):
        m = next(mid)
        ts = START + at
        cur.execute(
            "INSERT INTO chat_posts (chat_id, message_id, user_id, full_name, kind, ts_utc) VALUES (%s,%s,%s,%s,%s,%s)",
            (CHAT, m, user, NAMES[user], kind, ts),
        )
        if text is not None:
            cur.execute(
                "INSERT INTO messages (chat_id, message_id, user_id, full_name, text, reply_to_message_id, ts_utc)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (CHAT, m, user, NAMES[user], text, reply_to, ts),
            )
        return m

    def react(message_id, actor, emoji="😁"):
        cur.execute(
            "INSERT INTO message_reactions (chat_id, message_id, actor_id, reaction, reacted_utc) VALUES (%s,%s,%s,%s,%s)",
            (CHAT, message_id, actor, emoji, START + 3600),
        )

    # Учора — для середнього за тиждень: 10 постів.
    for i in range(10):
        post(PETRO, -3600 * 5 - i, "вчора")

    # Петро — балакун (12 коротких), Оля — Лев Толстой (3 довгих).
    petro = [post(PETRO, 60 * i, "ок") for i in range(12)]
    olya = [post(OLYA, 900 + i, "о" * 500) for i in range(3)]
    # Анонімний адмін пише найбільше, але номінацій не отримує.
    for i in range(20):
        post(ANON_ADMIN, 2000 + i, "оголошення " * 30)
    # Бот теж не людина.
    post(BOT, 3000, "я бот")

    # Реакції: Олі ставлять троє (у т.ч. вона сама собі — не рахується).
    for m in olya:
        react(m, PETRO)
        react(m, IVAN)
        react(m, OLYA)
    react(petro[0], IVAN)
    react(petro[0], IVAN, "❤")  # друга реакція тієї ж людини — та сама людина
    # Іван роздає найбільше.
    for m in petro[1:6]:
        react(m, IVAN)

    # Суперечка: ланцюжок Оля ↔ Петро + Іван, 6 повідомлень.
    root = post(MARTA, 5000, "Хто кращий: Bosch чи Leica?")
    a = post(OLYA, 5001, "Leica", reply_to=root)
    react(a, MARTA)
    b = post(PETRO, 5002, "Bosch", reply_to=a)
    c = post(OLYA, 5003, "Leica!", reply_to=b)
    d = post(PETRO, 5004, "Bosch!", reply_to=c)
    post(IVAN, 5005, "обидва норм", reply_to=root)
    post(OLYA, 5006, "ні", reply_to=d)

    # Фото: одне — баян тижневої давнини.
    for i, (fid, at) in enumerate((("dup", -6 * 86400), ("dup", 7000), ("fresh", 7001))):
        cur.execute(
            "INSERT INTO photo_messages (chat_id, message_id, user_id, ts_utc, file_unique_id) VALUES (%s,%s,%s,%s,%s)",
            (CHAT, 90_000 + i, PETRO, START + at, fid),
        )

    cur.execute(
        "INSERT INTO panbot_limits (user_id, chat_id, date, count) VALUES (%s,%s,'2026-12-19',3),(%s,%s,'2026-12-19',1),(%s,%s,'2026-12-18',9)",
        (OLYA, CHAT, PETRO, CHAT, IVAN, CHAT),
    )
    cur.execute(
        "INSERT INTO bot_rules (chat_id, created_utc, source_text, condition, action, cooldown_seconds, daily_limit,"
        " fired_day, fired_count) VALUES (%s, 0, 's', 'c', 'reply', 1, 5, '2026-12-19', 2)",
        (CHAT,),
    )


def test_day_stats_on_synthetic_chat(live_db):
    from src.daily_stats.stats import collect_day_stats

    with live_db() as conn, conn.cursor() as cur:
        _seed(cur)

    st = collect_day_stats(CHAT, START, END, "2026-12-19", BOT)

    # 12 Петра + 3 Олі + 7 суперечки; бот і анонімний адмін не рахуються.
    assert (st.posts, st.people) == (22, 4)
    assert st.week_avg == 10.0
    assert st.record is False, "менше 14 днів історії — рекордів не оголошуємо"
    assert st.talker == {"user_id": PETRO, "n": 14}
    assert st.writer["user_id"] == OLYA
    assert st.favorite == {"user_id": OLYA, "posts": 6, "got": 7}
    assert st.quality["user_id"] == OLYA
    assert st.generous == {"user_id": IVAN, "n": 10}
    # Марті відповіли двоє різних людей, Олі й Петру — по одній людині двічі.
    assert st.magnet == {"user_id": MARTA, "people": 2, "replies": 2}
    assert (st.pair["a"], st.pair["b"], st.pair["n"]) == (OLYA, PETRO, 4)
    assert st.dispute["msgs"] == 7 and st.dispute["depth"] == 6 and st.dispute["people"] == 4
    assert st.dispute["preview"] == "Хто кращий: Bosch чи Leica?"
    assert (st.photos, st.bayans) == (2, 1)
    assert (st.bot_calls, st.bot_callers, st.rule_fires) == (4, 2, 2)
    assert st.names[OLYA] == "Оля" and ANON_ADMIN not in st.names


def test_empty_day(live_db):
    from src.daily_stats.stats import collect_day_stats

    st = collect_day_stats(CHAT, START, END, "2026-12-19", BOT)
    assert st.posts == 0 and st.talker is None
