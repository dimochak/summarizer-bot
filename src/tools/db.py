import asyncio
import os
from contextlib import contextmanager
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from telegram import Chat
from datetime import datetime, timedelta

import src.tools.config as config

# Новини для банки потрібні лише за останні BANKA_WINDOW_HOURS — тиждень із запасом.
NEWS_RETENTION_DAYS = 7

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    chat_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL,
    user_id BIGINT,
    username TEXT,
    full_name TEXT,
    text TEXT,
    reply_to_message_id BIGINT,
    ts_utc BIGINT NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);

CREATE INDEX IF NOT EXISTS idx_messages_chat_ts ON messages(chat_id, ts_utc);

CREATE TABLE IF NOT EXISTS chats (
    chat_id BIGINT PRIMARY KEY,
    title TEXT,
    enabled INTEGER NOT NULL DEFAULT 0,
    custom_role TEXT
);

CREATE TABLE IF NOT EXISTS panbot_limits (
    user_id BIGINT NOT NULL,
    chat_id BIGINT NOT NULL,
    date TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, chat_id, date)
);

CREATE INDEX IF NOT EXISTS idx_panbot_limits_date ON panbot_limits(date);
    
CREATE TABLE IF NOT EXISTS photo_messages (
    chat_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL,
    user_id BIGINT,
    ts_utc BIGINT NOT NULL,
    file_unique_id TEXT,
    PRIMARY KEY (chat_id, message_id)
);

CREATE INDEX IF NOT EXISTS idx_photo_messages_chat_ts ON photo_messages(chat_id, ts_utc);

-- Новини для банки на баяни: ембединг, нормалізовані посилання й хеш медіа.
-- Живуть тиждень — банка дивиться лише на останні BANKA_WINDOW_HOURS.
CREATE TABLE IF NOT EXISTS news_items (
    chat_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL,
    user_id BIGINT,
    ts_utc BIGINT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT,
    urls TEXT[],
    media_hash BIGINT,
    embedding REAL[],
    reply_to_message_id BIGINT,
    PRIMARY KEY (chat_id, message_id)
);

CREATE INDEX IF NOT EXISTS idx_news_items_chat_ts ON news_items(chat_id, ts_utc);
    
CREATE TABLE IF NOT EXISTS user_traits (
    user_id BIGINT PRIMARY KEY,
    traits_json JSONB NOT NULL,
    updated_at_utc BIGINT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_user_traits_updated ON user_traits(updated_at_utc);

CREATE TABLE IF NOT EXISTS reaction_state (
    chat_id BIGINT NOT NULL,
    rule TEXT NOT NULL,
    last_fired_utc BIGINT NOT NULL,
    PRIMARY KEY (chat_id, rule)
);

-- Усі повідомлення чату з типом. messages тримає лише текст, а для топу за
-- реакціями потрібні й картинки, відео, гіфки без підпису.
CREATE TABLE IF NOT EXISTS chat_posts (
    chat_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL,
    user_id BIGINT,
    username TEXT,
    full_name TEXT,
    kind TEXT NOT NULL,
    preview TEXT,
    ts_utc BIGINT NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);

CREATE INDEX IF NOT EXISTS idx_chat_posts_chat_ts ON chat_posts(chat_id, ts_utc);

-- Реакції по людях. Telegram надсилає новий набір реакцій людини цілком,
-- тож рядки людини на повідомлення щоразу замінюються.
CREATE TABLE IF NOT EXISTS message_reactions (
    chat_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL,
    actor_id BIGINT NOT NULL,
    reaction TEXT NOT NULL,
    reacted_utc BIGINT NOT NULL,
    PRIMARY KEY (chat_id, message_id, actor_id, reaction)
);

CREATE TABLE IF NOT EXISTS bot_rules (
    id BIGSERIAL PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    created_by BIGINT,
    created_utc BIGINT NOT NULL,
    source_text TEXT NOT NULL,
    condition TEXT NOT NULL,
    action TEXT NOT NULL,
    instruction TEXT NOT NULL DEFAULT '',
    reaction TEXT,
    user_ids BIGINT[] NOT NULL DEFAULT '{}',
    target_names TEXT NOT NULL DEFAULT '',
    cooldown_seconds INTEGER NOT NULL,
    daily_limit INTEGER NOT NULL,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    last_fired_utc BIGINT NOT NULL DEFAULT 0,
    fired_day TEXT NOT NULL DEFAULT '',
    fired_count INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_bot_rules_chat ON bot_rules(chat_id) WHERE active;

CREATE TABLE IF NOT EXISTS air_alert_state (
    region TEXT PRIMARY KEY,
    active BOOLEAN NOT NULL,
    changed_utc BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS voice_limits (
    user_id BIGINT NOT NULL,
    chat_id BIGINT NOT NULL,
    date TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, chat_id, date)
);

CREATE INDEX IF NOT EXISTS idx_voice_limits_date ON voice_limits(date);

CREATE TABLE IF NOT EXISTS image_limits (
    user_id BIGINT NOT NULL,
    chat_id BIGINT NOT NULL,
    date TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, chat_id, date)
);

CREATE INDEX IF NOT EXISTS idx_image_limits_chat_date ON image_limits(chat_id, date);

-- Згода малювати людину з її обличчям (/face_on). Самих фото не зберігаємо:
-- лише прапорець і, якщо людина вказала своє фото з чату, його file_id
-- (посилання в Telegram). Інакше береться аватарка на момент малювання.
CREATE TABLE IF NOT EXISTS face_consent (
    user_id BIGINT PRIMARY KEY,
    photo_file_id TEXT,
    granted_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


_pool: ConnectionPool | None = None


def get_pool() -> ConnectionPool:
    """Пул з'єднань, створюваний лениво при першому зверненні."""
    global _pool
    if _pool is None:
        assert config.DATABASE_URL, "DATABASE_URL must be set to use Postgres"
        _pool = ConnectionPool(
            config.DATABASE_URL,
            min_size=1,
            max_size=int(os.getenv("DB_POOL_MAX_SIZE", "10")),
            kwargs={"row_factory": dict_row},
            # Скільки чекати вільного зʼєднання. Дефолт psycopg — 30 с, а PTB
            # обробляє апдейти по одному: коли база лежить, кожне повідомлення
            # тримало чергу пів хвилини, і бот відставав на години.
            timeout=float(os.getenv("DB_POOL_TIMEOUT", "5")),
            open=True,
        )
    return _pool


def close_pool() -> None:
    """Закриває пул. Потрібно тестам і коректному завершенню процесу."""
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


async def db_call(func, /, *args, **kwargs):
    """Виконує синхронний запит до БД у окремому потоці.

    psycopg тут синхронний, тож прямий виклик із async-хендлера блокує event
    loop: поки йде запит, бот не обробляє нічого іншого в жодному чаті.
    Пул зʼєднань прибрав вартість конекту, але не саме блокування.

    ConnectionPool розрахований на багатопотокове використання — кожен потік
    бере власне зʼєднання, тож переносити виклик у потік безпечно.
    """
    return await asyncio.to_thread(func, *args, **kwargs)


@contextmanager
def db():
    """З'єднання з пулу.

    Раніше кожен виклик відкривав НОВЕ з'єднання з Postgres. На одну відповідь
    бота припадало близько 30 конектів: is_bot_message, get_custom_role,
    get_user_traits, вибірка історії, ланцюжок реплаїв і два add_message.

    Транзакція комітиться на виході з блоку, тож явні conn.commit() всередині
    лишаються коректними, але вже не обов'язкові.
    """
    with get_pool().connection() as conn:
        yield conn


def init_db():
    with db() as conn, conn.cursor() as cur:
        # Спершу базова схема, потім міграції: ALTER не має сенсу до CREATE TABLE.
        statements = [stmt.strip() for stmt in SCHEMA.split(';') if stmt.strip()]
        for stmt in statements:
            cur.execute(stmt)

        # Міграції для БД, створених до появи цих колонок.
        # Помилку тут НЕ глушимо: мовчазний `except: pass` означав, що бот
        # стартував з несумісною схемою і падав пізніше на незрозумілому запиті.
        migrations = [
            "ALTER TABLE chats ADD COLUMN IF NOT EXISTS custom_role TEXT",
            "ALTER TABLE photo_messages ADD COLUMN IF NOT EXISTS file_unique_id TEXT",
            # Без автора неможливо відрізнити баян від самоповтору.
            "ALTER TABLE photo_messages ADD COLUMN IF NOT EXISTS user_id BIGINT",
            # Банка на перезбережені картинки: хеш відбирає схожі, а file_id
            # потрібен, щоб завантажити оригінал і порівняти через Decisions.
            # Не file_id: так звалась стара колонка petfinder, у старих БД вона є.
            "ALTER TABLE photo_messages ADD COLUMN IF NOT EXISTS phash BIGINT",
            "ALTER TABLE photo_messages ADD COLUMN IF NOT EXISTS hash_file_id TEXT",
            # Альбом: Telegram надсилає кожне фото окремим повідомленням зі
            # спільним media_group_id, а знайти решту за ним API не дає.
            # Індекс тут, а не в SCHEMA: на старих БД колонки ще немає.
            "ALTER TABLE chat_posts ADD COLUMN IF NOT EXISTS media_group_id TEXT",
            """CREATE INDEX IF NOT EXISTS idx_chat_posts_media_group
               ON chat_posts(chat_id, media_group_id) WHERE media_group_id IS NOT NULL""",
            # photo_messages.file_id більше не пишеться (його читав лише petfinder),
            # але в наявних БД колонка має NOT NULL і без цього INSERT впав би.
            # Дані не чіпаємо — знімаємо лише обмеження. Умова обов'язкова: на
            # чистій БД колонки вже немає, і беззастережний ALTER зупинив би старт.
            """DO $$
               BEGIN
                   IF EXISTS (SELECT 1 FROM information_schema.columns
                              WHERE table_name = 'photo_messages'
                                AND column_name = 'file_id') THEN
                       ALTER TABLE photo_messages ALTER COLUMN file_id DROP NOT NULL;
                   END IF;
               END $$""",
        ]
        for stmt in migrations:
            try:
                cur.execute(stmt)
            except Exception:
                config.log.exception("Міграція не застосувалась: %s", stmt)
                raise
        conn.commit()
    enable_daily_summaries_for_all_allowed_chats()

def add_message(
    chat_id, message_id, user_id, username, full_name, text, reply_to_message_id, ts_utc
):
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO messages
               (chat_id, message_id, user_id, username, full_name, text, reply_to_message_id, ts_utc)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (chat_id, message_id) DO NOTHING""",
            (
                chat_id,
                message_id,
                user_id,
                username,
                full_name,
                text,
                reply_to_message_id,
                ts_utc,
            ),
        )
        conn.commit()
        # True — записали; False — таке повідомлення вже було.
        return cur.rowcount == 1


def ensure_chat_record(chat: Chat, *, enable_default: int = 1):
    title = chat.title or chat.username or str(chat.id)
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO chats(chat_id, title, enabled) VALUES (%s, %s, %s) ON CONFLICT (chat_id) DO NOTHING",
            (chat.id, title, enable_default),
        )
        cur.execute(
            "UPDATE chats SET title=%s WHERE chat_id=%s AND (title IS NULL OR title<>%s)",
            (title, chat.id, title),
        )
        conn.commit()



def enable_daily_summaries_for_all_allowed_chats():
    with db() as conn:
        cur = conn.cursor()
        for chat_id in config.ALLOWED_CHAT_IDS:
            cur.execute("SELECT enabled FROM chats WHERE chat_id=%s", (chat_id,))
            row = cur.fetchone()
            if row is None:
                cur.execute(
                    "INSERT INTO chats (chat_id, enabled) VALUES (%s, 1) ON CONFLICT (chat_id) DO NOTHING",
                    (chat_id,),
                )
                config.log.info(f"Inserted chat_id {chat_id} with enabled=1 in chats table")
            else:
                if row["enabled"] != 1:
                    cur.execute("UPDATE chats SET enabled=1 WHERE chat_id=%s", (chat_id,))
                    config.log.info(f"Updated chat_id {chat_id} to enabled=1 in chats table")
        conn.commit()


def set_summaries_enabled(chat_id: int, enabled: bool) -> None:
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE chats SET enabled=%s WHERE chat_id=%s",
            (1 if enabled else 0, chat_id),
        )
        conn.commit()


def is_summaries_enabled(chat_id: int) -> bool:
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT enabled FROM chats WHERE chat_id=%s", (chat_id,))
        row = cur.fetchone()
        return bool(row and row["enabled"] == 1)


def get_messages_between(chat_id: int, start_ts_utc: int, end_ts_utc: int) -> list[dict]:
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT * FROM messages WHERE chat_id=%s AND ts_utc>=%s AND ts_utc<%s "
            "ORDER BY ts_utc ASC",
            (chat_id, start_ts_utc, end_ts_utc),
        )
        return [dict(r) for r in cur.fetchall()]


def get_last_messages(chat_id: int, limit: int) -> list[dict]:
    """Останні N повідомлень у хронологічному порядку."""
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT text, full_name, username, ts_utc, user_id, message_id, reply_to_message_id
               FROM messages
               WHERE chat_id = %s
               ORDER BY ts_utc DESC LIMIT %s""",
            (chat_id, limit),
        )
        return list(cur.fetchall())[::-1]


def search_messages(
    chat_id: int, query: str, since_ts_utc: int, limit: int
) -> list[dict]:
    """Пошук по тексту повідомлень чату.

    Навмисно простий ILIKE по кожному слову запиту: повнотекстовий пошук
    Postgres погано працює з українською морфологією без окремого словника,
    а семантичний пошук зʼявиться у Фазі 5 разом із pgvector.
    """
    words = [w for w in query.split() if len(w) > 2][:5]
    if not words:
        return []

    conditions = " AND ".join(["text ILIKE %s"] * len(words))
    params = [chat_id, since_ts_utc, *(f"%{w}%" for w in words), limit]

    with db() as conn, conn.cursor() as cur:
        cur.execute(
            f"""SELECT text, full_name, username, ts_utc, user_id, message_id
                FROM messages
                WHERE chat_id = %s
                  AND ts_utc >= %s
                  AND text IS NOT NULL
                  AND {conditions}
                ORDER BY ts_utc DESC
                LIMIT %s""",
            params,
        )
        return list(cur.fetchall())[::-1]


def get_messages_since(chat_id: int, start_ts_utc: int) -> list[dict]:
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT text, full_name, username, ts_utc, user_id, message_id, reply_to_message_id
               FROM messages
               WHERE chat_id = %s AND ts_utc >= %s
               ORDER BY ts_utc ASC""",
            (chat_id, start_ts_utc),
        )
        return list(cur.fetchall())


def is_reaction_on_cooldown(chat_id: int, rule: str, now_ts: int, cooldown_s: int) -> bool:
    """Дешева перевірка до LLM-підтвердження: на кулдауні моделі кликати нема сенсу."""
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT last_fired_utc FROM reaction_state WHERE chat_id=%s AND rule=%s",
            (chat_id, rule),
        )
        row = cur.fetchone()
        return bool(row and row["last_fired_utc"] > now_ts - cooldown_s)


def claim_reaction(chat_id: int, rule: str, now_ts: int, cooldown_s: int) -> bool:
    """Атомарно займає слот реакції. True — можна постити, False — кулдаун.

    Перевірка й запис одним запитом: UPDATE спрацьовує лише тоді, коли
    кулдаун минув, тож два майже одночасні повідомлення не запостять дві
    картинки.
    """
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO reaction_state (chat_id, rule, last_fired_utc)
               VALUES (%s, %s, %s)
               ON CONFLICT (chat_id, rule) DO UPDATE
                 SET last_fired_utc = EXCLUDED.last_fired_utc
                 WHERE reaction_state.last_fired_utc <= %s
               RETURNING last_fired_utc""",
            (chat_id, rule, now_ts, now_ts - cooldown_s),
        )
        claimed = cur.fetchone() is not None
        conn.commit()
        return claimed


def record_air_alert_state(region: str, active: bool, now_ts: int) -> str:
    """Зберігає стан тривоги й каже, що сталося.

    "init"    — стану ще не було: записали, але це не перехід, постити не треба;
    "same"    — нічого не змінилось;
    "changed" — тривога почалась або скінчилась.

    Стан у БД, а не в памʼяті, щоб деплой посеред тривоги не загубив відбій.
    region — «джерело:регіон», тож зміна джерела починає з чистого «init».
    """
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT active FROM air_alert_state WHERE region=%s FOR UPDATE",
            (region,),
        )
        row = cur.fetchone()
        if row is not None and row["active"] == active:
            conn.commit()
            return "same"
        cur.execute(
            """INSERT INTO air_alert_state (region, active, changed_utc)
               VALUES (%s, %s, %s)
               ON CONFLICT (region) DO UPDATE
                 SET active = EXCLUDED.active, changed_utc = EXCLUDED.changed_utc""",
            (region, active, now_ts),
        )
        conn.commit()
        return "init" if row is None else "changed"


def upsert_chat_post(
    chat_id: int,
    message_id: int,
    user_id: int | None,
    username: str | None,
    full_name: str | None,
    kind: str,
    preview: str | None,
    ts_utc: int,
    media_group_id: str | None = None,
) -> None:
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO chat_posts
                   (chat_id, message_id, user_id, username, full_name, kind, preview, ts_utc,
                    media_group_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (chat_id, message_id) DO NOTHING""",
            (chat_id, message_id, user_id, username, full_name, kind, preview, ts_utc,
             media_group_id),
        )
        conn.commit()


def get_media_group_message_ids(chat_id: int, media_group_id: str) -> list[int]:
    """Усі повідомлення альбому в порядку надсилання."""
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT message_id FROM chat_posts
               WHERE chat_id = %s AND media_group_id = %s
               ORDER BY message_id""",
            (chat_id, media_group_id),
        )
        return [r["message_id"] for r in cur.fetchall()]


def set_message_reactions(
    chat_id: int, message_id: int, actor_id: int, reactions: list[str], ts_utc: int
) -> None:
    """Замінює реакції людини на повідомлення. Порожній список — зняла всі."""
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            "DELETE FROM message_reactions WHERE chat_id=%s AND message_id=%s AND actor_id=%s",
            (chat_id, message_id, actor_id),
        )
        for reaction in dict.fromkeys(reactions):
            cur.execute(
                """INSERT INTO message_reactions
                       (chat_id, message_id, actor_id, reaction, reacted_utc)
                   VALUES (%s, %s, %s, %s, %s)""",
                (chat_id, message_id, actor_id, reaction, ts_utc),
            )
        conn.commit()


def get_top_posts(chat_id: int, start_ts_utc: int, end_ts_utc: int, limit: int) -> list[dict]:
    """Пости за проміжок, відсортовані за кількістю людей, що відреагували.

    Людина рахується один раз, навіть якщо поставила кілька реакцій.
    Реакція автора на власний пост не рахується.
    """
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT p.message_id, p.user_id, p.username, p.full_name,
                      COUNT(DISTINCT r.actor_id) AS reactors
               FROM chat_posts p
               JOIN message_reactions r
                 ON r.chat_id = p.chat_id AND r.message_id = p.message_id
               WHERE p.chat_id = %s AND p.ts_utc >= %s AND p.ts_utc < %s
                 AND r.actor_id IS DISTINCT FROM p.user_id
               GROUP BY p.message_id, p.user_id, p.username, p.full_name, p.ts_utc
               ORDER BY reactors DESC, COUNT(*) DESC, p.ts_utc ASC
               LIMIT %s""",
            (chat_id, start_ts_utc, end_ts_utc, limit),
        )
        return cur.fetchall()


def get_enabled_chat_ids() -> list[int]:
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT chat_id FROM chats WHERE enabled=1")
        return [r["chat_id"] for r in cur.fetchall()]


def get_panbot_usage(user_id: int, chat_id: int, date: str) -> int:
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT count FROM panbot_limits WHERE user_id=%s AND chat_id=%s AND date=%s",
            (user_id, chat_id, date),
        )
        row = cur.fetchone()
        return row["count"] if row else 0


def increment_panbot_usage(user_id: int, chat_id: int, date: str) -> int:
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO panbot_limits (user_id, chat_id, date, count)
               VALUES (%s, %s, %s, 1)
               ON CONFLICT (user_id, chat_id, date)
               DO UPDATE SET count = panbot_limits.count + 1
               RETURNING count""",
            (user_id, chat_id, date),
        )
        new_count = cur.fetchone()["count"]
        conn.commit()
        return new_count


def claim_voice_slot(user_id: int, chat_id: int, date: str) -> int:
    """Атомарно займає слот на розшифровку й повертає новий лічильник.

    Лічильник росте й понад ліміт: так видно, яке саме голосове перше
    вилізло за межу, і попередження про ліміт шлеться лише раз.
    """
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO voice_limits (user_id, chat_id, date, count)
               VALUES (%s, %s, %s, 1)
               ON CONFLICT (user_id, chat_id, date)
               DO UPDATE SET count = voice_limits.count + 1
               RETURNING count""",
            (user_id, chat_id, date),
        )
        new_count = cur.fetchone()["count"]
        conn.commit()
        return new_count


def release_voice_slot(user_id: int, chat_id: int, date: str) -> None:
    """Повертає слот, якщо розшифровка не вдалась: технічний збій квоту не зʼїдає."""
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE voice_limits SET count = count - 1
               WHERE user_id=%s AND chat_id=%s AND date=%s AND count > 0""",
            (user_id, chat_id, date),
        )
        conn.commit()


def claim_image_slot(
    user_id: int, chat_id: int, date: str, user_limit: int, chat_limit: int
) -> str | None:
    """Займає слот на картинку. None — зайнято; "user" чи "chat" — який ліміт вичерпано.

    Картинка коштує центи, а не частки цента, тож обидва ліміти перевіряємо
    й займаємо атомарно: блокування на чат не дає двом одночасним «намалюй»
    проскочити повз стелю чату.
    """
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(%s)", (chat_id,))
        cur.execute(
            """SELECT coalesce(sum(count), 0) AS chat_n,
                      coalesce(sum(count) FILTER (WHERE user_id = %s), 0) AS user_n
               FROM image_limits WHERE chat_id = %s AND date = %s""",
            (user_id, chat_id, date),
        )
        row = cur.fetchone()
        if row["user_n"] >= user_limit:
            conn.commit()
            return "user"
        if row["chat_n"] >= chat_limit:
            conn.commit()
            return "chat"
        cur.execute(
            """INSERT INTO image_limits (user_id, chat_id, date, count)
               VALUES (%s, %s, %s, 1)
               ON CONFLICT (user_id, chat_id, date)
               DO UPDATE SET count = image_limits.count + 1""",
            (user_id, chat_id, date),
        )
        conn.commit()
        return None


def release_image_slot(user_id: int, chat_id: int, date: str) -> None:
    """Повертає слот: збій чи відмова модерації ліміт не зʼїдають."""
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE image_limits SET count = count - 1
               WHERE user_id=%s AND chat_id=%s AND date=%s AND count > 0""",
            (user_id, chat_id, date),
        )
        conn.commit()


def get_image_usage(user_id: int, chat_id: int, date: str) -> int:
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT count FROM image_limits WHERE user_id=%s AND chat_id=%s AND date=%s",
            (user_id, chat_id, date),
        )
        row = cur.fetchone()
        return row["count"] if row else 0


def set_face_consent(user_id: int, photo_file_id: str | None = None) -> None:
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO face_consent (user_id, photo_file_id) VALUES (%s, %s)
               ON CONFLICT (user_id)
               DO UPDATE SET photo_file_id = EXCLUDED.photo_file_id, granted_at = now()""",
            (user_id, photo_file_id),
        )
        conn.commit()


def revoke_face_consent(user_id: int) -> bool:
    """True — згода була й тепер знята."""
    with db() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM face_consent WHERE user_id = %s", (user_id,))
        conn.commit()
        return cur.rowcount > 0


def get_face_consents(user_ids: list[int]) -> dict[int, str | None]:
    """{user_id: photo_file_id або None (тоді — аватарка)} для тих, хто погодився."""
    if not user_ids:
        return {}
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT user_id, photo_file_id FROM face_consent WHERE user_id = ANY(%s)",
            (list(user_ids),),
        )
        return {r["user_id"]: r["photo_file_id"] for r in cur.fetchall()}


def is_bot_message(chat_id: int, message_id: int) -> bool:
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT user_id FROM messages WHERE chat_id=%s AND message_id=%s",
            (chat_id, message_id),
        )
        row = cur.fetchone()
        return row is not None and row["user_id"] == config.BOT_USER_ID

def get_bot_drawing(chat_id: int, message_id: int) -> str | None:
    """Запис про малюнок бота («[намалював: опис] підпис») або None, якщо це не малюнок."""
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT text FROM messages
               WHERE chat_id=%s AND message_id=%s AND user_id=%s AND text LIKE %s""",
            (chat_id, message_id, config.BOT_USER_ID, "[намалював:%"),
        )
        row = cur.fetchone()
        return row["text"] if row else None


def upsert_photo_message(
    chat_id: int,
    message_id: int,
    ts_utc: int,
    file_unique_id: str | None = None,
    user_id: int | None = None,
):
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO photo_messages (chat_id, message_id, user_id, ts_utc, file_unique_id)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (chat_id, message_id)
               DO UPDATE SET
               user_id=EXCLUDED.user_id,
               ts_utc=EXCLUDED.ts_utc,
               file_unique_id=EXCLUDED.file_unique_id""",
            (chat_id, message_id, user_id, ts_utc, file_unique_id),
        )
        conn.commit()


def get_duplicate_photo_message_id(
    chat_id: int,
    file_unique_id: str,
    exclude_message_id: int | None = None,
    user_id: int | None = None,
) -> int | None:
    """message_id оригіналу, якщо картинка — баян; інакше None.

    Самоповтор баяном не вважається: якщо цей самий користувач уже публікував
    цю картинку раніше, мовчимо. Саме «вже публікував сам», а не «оригінал
    від іншої людини»: інакше автор, що повторив власний мем після чужого
    репосту, отримав би звинувачення з посиланням на той репост, а людина,
    яку вже підколов бот, отримувала б підколку за кожне повторення.
    """
    if not file_unique_id:
        return None
    with db() as conn, conn.cursor() as cur:
        if user_id is not None:
            self_query = (
                "SELECT 1 FROM photo_messages "
                "WHERE chat_id=%s AND file_unique_id=%s AND user_id=%s"
            )
            self_params = [chat_id, file_unique_id, user_id]
            if exclude_message_id:
                self_query += " AND message_id != %s"
                self_params.append(exclude_message_id)
            cur.execute(self_query + " LIMIT 1", self_params)
            if cur.fetchone():
                return None

        query = "SELECT message_id FROM photo_messages WHERE chat_id=%s AND file_unique_id=%s"
        params = [chat_id, file_unique_id]
        if exclude_message_id:
            query += " AND message_id != %s"
            params.append(exclude_message_id)
        query += " ORDER BY ts_utc ASC LIMIT 1"
        cur.execute(query, params)
        row = cur.fetchone()
        return row["message_id"] if row else None

def set_photo_hash(chat_id: int, message_id: int, phash: int, hash_file_id: str | None) -> None:
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE photo_messages SET phash=%s, hash_file_id=%s WHERE chat_id=%s AND message_id=%s",
            (phash, hash_file_id, chat_id, message_id),
        )


def photos_with_hash(chat_id: int, since_ts: int, exclude_message_id: int) -> list[dict]:
    """Фото чату з хешем, від найстарішого. За місяць це кілька тисяч рядків —
    відстань рахуємо в Python, щоб не залежати від бітових функцій Postgres."""
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT message_id, user_id, ts_utc, phash, hash_file_id FROM photo_messages
               WHERE chat_id=%s AND ts_utc >= %s AND phash IS NOT NULL AND message_id != %s
               ORDER BY ts_utc""",
            (chat_id, since_ts, exclude_message_id),
        )
        return cur.fetchall()


def add_news_item(
    chat_id: int,
    message_id: int,
    user_id: int | None,
    ts_utc: int,
    kind: str,
    text: str | None,
    urls: list[str],
    media_hash: int | None,
    embedding: list[float] | None,
    reply_to_message_id: int | None,
) -> None:
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO news_items (chat_id, message_id, user_id, ts_utc, kind, text, urls,
                                       media_hash, embedding, reply_to_message_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s::text[], %s, %s::real[], %s)
               ON CONFLICT (chat_id, message_id) DO NOTHING""",
            (chat_id, message_id, user_id, ts_utc, kind, text, urls, media_hash, embedding,
             reply_to_message_id),
        )


def recent_news_items(chat_id: int, since_ts: int) -> list[dict]:
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT message_id, user_id, ts_utc, kind, text, urls, media_hash, embedding,
                      reply_to_message_id
               FROM news_items WHERE chat_id=%s AND ts_utc >= %s ORDER BY ts_utc""",
            (chat_id, since_ts),
        )
        return cur.fetchall()


def upsert_user_traits(user_id: int, traits_json: dict, updated_at_utc: int):
    import json as _json
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO user_traits (user_id, traits_json, updated_at_utc)
               VALUES (%s, %s::jsonb, %s)
               ON CONFLICT (user_id)
               DO UPDATE SET traits_json=EXCLUDED.traits_json,
                             updated_at_utc=EXCLUDED.updated_at_utc""",
            (user_id, _json.dumps(traits_json), updated_at_utc),
        )
        conn.commit()


def get_custom_role(chat_id: int) -> str | None:
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT custom_role FROM chats WHERE chat_id=%s", (chat_id,))
        row = cur.fetchone()
        return row["custom_role"] if row else None


def set_custom_role(chat_id: int, role: str | None):
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE chats SET custom_role=%s WHERE chat_id=%s",
            (role, chat_id),
        )
        conn.commit()


def get_user_traits(user_id: int) -> dict | None:
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT traits_json FROM user_traits WHERE user_id=%s", (user_id,))
        row = cur.fetchone()
        return row["traits_json"] if row else None


def find_chat_participants(chat_id: int, name: str, limit: int = 3) -> list[dict]:
    """Учасники чату, чиє імʼя або юзернейм схожі на заданий рядок.

    Потрібно, бо модель знає людину на імʼя, а traits лежать за user_id.
    """
    pattern = f"%{name.strip()}%"
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT user_id,
                      MAX(full_name) AS full_name,
                      MAX(username)  AS username,
                      COUNT(*)       AS messages_count
               FROM messages
               WHERE chat_id = %s
                 AND user_id IS NOT NULL
                 AND user_id <> %s
                 AND (full_name ILIKE %s OR username ILIKE %s)
               GROUP BY user_id
               ORDER BY messages_count DESC
               LIMIT %s""",
            (chat_id, config.BOT_USER_ID, pattern, pattern, limit),
        )
        return list(cur.fetchall())


def get_user_recent_messages(chat_id: int, user_id: int, limit: int = 40) -> list[dict]:
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT text, ts_utc
               FROM messages
               WHERE chat_id = %s AND user_id = %s AND text IS NOT NULL
               ORDER BY ts_utc DESC
               LIMIT %s""",
            (chat_id, user_id, limit),
        )
        return list(cur.fetchall())


def get_user_ids_with_stale_traits(cutoff_ts: int, limit: int) -> list[int]:
    """Користувачі, чий профіль застарів або якого ще немає.

    Беремо лише тих, хто є в messages: там діє retention, тож це живі учасники,
    а не всі, кого бот колись бачив.
    """
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT m.user_id
               FROM messages m
               LEFT JOIN user_traits t ON t.user_id = m.user_id
               WHERE m.user_id IS NOT NULL
                 AND m.user_id <> %s
               GROUP BY m.user_id, t.updated_at_utc
               HAVING t.updated_at_utc IS NULL OR t.updated_at_utc < %s
               ORDER BY t.updated_at_utc NULLS FIRST
               LIMIT %s""",
            (config.BOT_USER_ID, cutoff_ts, limit),
        )
        return [r["user_id"] for r in cur.fetchall()]


def _get_last_user_messages(user_id: int, limit: int = 500) -> list[dict]:
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT chat_id, message_id, ts_utc, username, full_name, text
               FROM messages
               WHERE user_id=%s AND text IS NOT NULL
               ORDER BY ts_utc DESC
               LIMIT %s""",
            (user_id, limit),
        )
        return list(cur.fetchall())


def cleanup_old_data(days: int):
    now_kyiv = datetime.now(config.KYIV)
    cutoff_dt = now_kyiv - timedelta(days=days)
    
    cutoff_ts = int(cutoff_dt.timestamp())
    # date in panbot_limits is stored as TEXT 'YYYY-MM-DD'
    cutoff_date = cutoff_dt.strftime("%Y-%m-%d")

    with db() as conn, conn.cursor() as cur:
        # Cleanup messages
        cur.execute("DELETE FROM messages WHERE ts_utc < %s", (cutoff_ts,))
        deleted_messages = cur.rowcount

        # Cleanup pet photos
        # Cleanup photo messages
        cur.execute("DELETE FROM photo_messages WHERE ts_utc < %s", (cutoff_ts,))
        deleted_photos = cur.rowcount

        # Cleanup panbot limits
        cur.execute("DELETE FROM panbot_limits WHERE date < %s", (cutoff_date,))
        deleted_limits = cur.rowcount

        cur.execute("DELETE FROM voice_limits WHERE date < %s", (cutoff_date,))
        deleted_limits += cur.rowcount

        cur.execute("DELETE FROM image_limits WHERE date < %s", (cutoff_date,))
        deleted_limits += cur.rowcount

        cur.execute("DELETE FROM chat_posts WHERE ts_utc < %s", (cutoff_ts,))
        news_cutoff = int((now_kyiv - timedelta(days=NEWS_RETENTION_DAYS)).timestamp())
        cur.execute("DELETE FROM news_items WHERE ts_utc < %s", (news_cutoff,))
        cur.execute("DELETE FROM message_reactions WHERE reacted_utc < %s", (cutoff_ts,))

        conn.commit()

    config.log.info(
        f"Database cleanup completed (retention: {days} days). "
        f"Deleted: {deleted_messages} messages, "
        f"{deleted_photos} photo messages, {deleted_limits} limit records."
    )

# --- правила автономних реакцій ---

_RULE_COLUMNS = """id, chat_id, condition, action, instruction, reaction, user_ids,
                   target_names, cooldown_seconds, daily_limit, last_fired_utc,
                   fired_day, fired_count"""


def add_rule(
    chat_id: int,
    created_by: int,
    created_utc: int,
    source_text: str,
    condition: str,
    action: str,
    instruction: str,
    reaction: str | None,
    user_ids: list[int],
    target_names: str,
    cooldown_seconds: int,
    daily_limit: int,
) -> int:
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """INSERT INTO bot_rules (chat_id, created_by, created_utc, source_text, condition,
                                      action, instruction, reaction, user_ids, target_names,
                                      cooldown_seconds, daily_limit)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               RETURNING id""",
            (chat_id, created_by, created_utc, source_text, condition, action, instruction,
             reaction, user_ids, target_names, cooldown_seconds, daily_limit),
        )
        rule_id = cur.fetchone()["id"]
        conn.commit()
        return rule_id


def get_active_rules(chat_id: int) -> list[dict]:
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT {_RULE_COLUMNS} FROM bot_rules WHERE chat_id=%s AND active ORDER BY id",
            (chat_id,),
        )
        return list(cur.fetchall())


def deactivate_rule(chat_id: int, rule_id: int) -> bool:
    """М'яке видалення: рядок лишається, щоб було видно історію правил."""
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE bot_rules SET active=FALSE WHERE chat_id=%s AND id=%s AND active RETURNING id",
            (chat_id, rule_id),
        )
        done = cur.fetchone() is not None
        conn.commit()
        return done


def claim_rule_fire(rule_id: int, now_ts: int, day: str) -> bool:
    """Атомарно займає спрацювання правила з урахуванням кулдауну й денного ліміту.

    Як і claim_reaction: перевірка й запис одним UPDATE, тож два майже
    одночасні повідомлення не дадуть двох відповідей.
    """
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """UPDATE bot_rules
               SET last_fired_utc = %(now)s,
                   fired_count = CASE WHEN fired_day = %(day)s THEN fired_count + 1 ELSE 1 END,
                   fired_day = %(day)s
               WHERE id = %(id)s
                 AND active
                 AND last_fired_utc <= %(now)s - cooldown_seconds
                 AND (fired_day <> %(day)s OR fired_count < daily_limit)
               RETURNING id""",
            {"id": rule_id, "now": now_ts, "day": day},
        )
        claimed = cur.fetchone() is not None
        conn.commit()
        return claimed


def list_chat_participants(chat_id: int, since_ts_utc: int, limit: int = 80) -> list[dict]:
    """Активні учасники чату — щоб модель зіставила «Женю» з конкретним user_id."""
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT user_id,
                      MAX(full_name) AS full_name,
                      MAX(username)  AS username,
                      COUNT(*)       AS messages_count
               FROM messages
               WHERE chat_id = %s AND ts_utc >= %s
                 AND user_id IS NOT NULL AND user_id <> %s
               GROUP BY user_id
               ORDER BY messages_count DESC
               LIMIT %s""",
            (chat_id, since_ts_utc, config.BOT_USER_ID, limit),
        )
        return list(cur.fetchall())


def find_user_by_username(chat_id: int, username: str) -> dict | None:
    """Учасник чату за точним юзернеймом — за всю збережену історію, а не лише активні."""
    with db() as conn, conn.cursor() as cur:
        cur.execute(
            """SELECT user_id, MAX(full_name) AS full_name, MAX(username) AS username,
                      COUNT(*) AS messages_count
               FROM messages
               WHERE chat_id = %s AND lower(username) = lower(%s) AND user_id IS NOT NULL
               GROUP BY user_id
               ORDER BY messages_count DESC
               LIMIT 1""",
            (chat_id, username),
        )
        return cur.fetchone()
