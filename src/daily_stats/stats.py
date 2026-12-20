"""Збір «Цифр дня»: усе рахується SQL-ем, без жодного виклику моделі.

Кожна номінація — окремий невеликий запит по одному дню одного чату
(~1–2 тис. рядків), тож разом це частки секунди раз на добу.
"""
from dataclasses import dataclass, field

import src.tools.db as db_mod

# Службові акаунти Telegram: анонімні адміни (GroupAnonymousBot), пости від
# імені каналу (Channel_Bot) і сам Telegram. Це не люди, номінації їм не даємо.
SERVICE_USER_IDS = (1087968824, 136817688, 777000)

DAY = 86400
WEEK_DAYS = 7
RECORD_DAYS = 30
# Рекорд за 30 днів має сенс, лише коли є з чим порівнювати.
RECORD_MIN_HISTORY_DAYS = 14

_KYIV_DATE = "date(to_timestamp({col}) AT TIME ZONE 'Europe/Kyiv')"


@dataclass
class DayStats:
    posts: int = 0
    people: int = 0
    week_avg: float | None = None
    record: bool = False
    peak: dict | None = None          # slot_utc, n, message_id
    talker: dict | None = None        # user_id, n
    writer: dict | None = None        # user_id, chars
    favorite: dict | None = None      # user_id, got, posts
    quality: dict | None = None       # user_id, got, posts
    generous: dict | None = None      # user_id, n
    magnet: dict | None = None        # user_id, people, replies
    pair: dict | None = None          # a, b, n
    dispute: dict | None = None       # message_id, msgs, people, depth, preview
    photos: int = 0
    bayans: int = 0
    bot_calls: int = 0
    bot_callers: int = 0
    rule_fires: int = 0
    names: dict = field(default_factory=dict)  # user_id → імʼя для показу


def _one(cur, sql: str, params: dict) -> dict | None:
    cur.execute(sql, params)
    return cur.fetchone()


def collect_day_stats(chat_id: int, start_ts: int, end_ts: int, day: str, bot_id: int) -> DayStats:
    """Статистика чату за [start_ts, end_ts). day — дата в Києві, YYYY-MM-DD."""
    p = {
        "c": chat_id,
        "s": start_ts,
        "e": end_ts,
        "day": day,
        "x": list(SERVICE_USER_IDS) + [bot_id],
    }
    # Людина = є user_id і це не бот і не службовий акаунт.
    human = "{a}.user_id IS NOT NULL AND {a}.user_id <> ALL(%(x)s)"
    posts_in_day = (
        "FROM chat_posts p WHERE p.chat_id = %(c)s AND p.ts_utc >= %(s)s AND p.ts_utc < %(e)s AND "
        + human.format(a="p")
    )
    st = DayStats()

    with db_mod.db() as conn, conn.cursor() as cur:
        row = _one(cur, f"SELECT count(*) AS n, count(DISTINCT p.user_id) AS people {posts_in_day}", p)
        st.posts, st.people = row["n"], row["people"]
        if not st.posts:
            return st

        # Середнє за попередній тиждень — лише по днях, коли чат щось писав.
        row = _one(cur, f"""
            SELECT count(*)::float / NULLIF(count(DISTINCT {_KYIV_DATE.format(col='p.ts_utc')}), 0) AS avg
            FROM chat_posts p
            WHERE p.chat_id = %(c)s AND p.ts_utc >= %(s)s - {WEEK_DAYS * DAY} AND p.ts_utc < %(s)s
              AND {human.format(a='p')}""", p)
        st.week_avg = row["avg"]

        row = _one(cur, f"""
            SELECT max(n) AS best, count(*) AS days FROM (
                SELECT {_KYIV_DATE.format(col='p.ts_utc')} AS d, count(*) AS n
                FROM chat_posts p
                WHERE p.chat_id = %(c)s AND p.ts_utc >= %(s)s - {RECORD_DAYS * DAY} AND p.ts_utc < %(s)s
                  AND {human.format(a='p')}
                GROUP BY 1) t""", p)
        st.record = bool(row["days"] >= RECORD_MIN_HISTORY_DAYS and st.posts > (row["best"] or 0))

        # 10-хвилинні слоти: Київ зсунутий від UTC на цілі години, тож межі збігаються.
        st.peak = _one(cur, f"""
            SELECT p.ts_utc / 600 * 600 AS slot_utc, count(*) AS n, min(p.message_id) AS message_id
            {posts_in_day} GROUP BY 1 ORDER BY n DESC, slot_utc LIMIT 1""", p)

        st.talker = _one(cur, f"""
            SELECT p.user_id, count(*) AS n {posts_in_day}
            GROUP BY 1 ORDER BY n DESC, p.user_id LIMIT 1""", p)

        st.writer = _one(cur, f"""
            SELECT m.user_id, sum(length(m.text)) AS chars
            FROM messages m
            WHERE m.chat_id = %(c)s AND m.ts_utc >= %(s)s AND m.ts_utc < %(e)s AND {human.format(a='m')}
            GROUP BY 1 ORDER BY chars DESC NULLS LAST, m.user_id LIMIT 1""", p)

        # Людина рахується раз на пост, навіть із кількома реакціями — як у топі.
        # Реакції автора на власні пости не рахуються.
        cur.execute(f"""
            SELECT p.user_id, count(DISTINCT p.message_id) AS posts, count(r.actor_id) AS got
            FROM chat_posts p
            LEFT JOIN (SELECT DISTINCT chat_id, message_id, actor_id FROM message_reactions) r
              ON r.chat_id = p.chat_id AND r.message_id = p.message_id AND r.actor_id <> p.user_id
            WHERE p.chat_id = %(c)s AND p.ts_utc >= %(s)s AND p.ts_utc < %(e)s AND {human.format(a='p')}
            GROUP BY 1""", p)
        authors = [r for r in cur.fetchall() if r["got"]]
        if authors:
            st.favorite = max(authors, key=lambda r: (r["got"], -r["user_id"]))
            regulars = [r for r in authors if r["posts"] >= 5]
            if regulars:
                st.quality = max(regulars, key=lambda r: (r["got"] / r["posts"], r["got"]))

        st.generous = _one(cur, """
            SELECT r.actor_id AS user_id, count(*) AS n
            FROM message_reactions r
            WHERE r.chat_id = %(c)s AND r.reacted_utc >= %(s)s AND r.reacted_utc < %(e)s
              AND r.actor_id <> ALL(%(x)s)
            GROUP BY 1 ORDER BY n DESC, r.actor_id LIMIT 1""", p)

        # Реплаї — з messages (там є reply_to), автор оригіналу — з chat_posts,
        # бо відповідають і на картинки без підпису.
        replies = f"""
            FROM messages m
            JOIN chat_posts t ON t.chat_id = m.chat_id AND t.message_id = m.reply_to_message_id
            WHERE m.chat_id = %(c)s AND m.ts_utc >= %(s)s AND m.ts_utc < %(e)s
              AND {human.format(a='m')} AND {human.format(a='t')} AND m.user_id <> t.user_id"""
        st.magnet = _one(cur, f"""
            SELECT t.user_id, count(DISTINCT m.user_id) AS people, count(*) AS replies {replies}
            GROUP BY 1 ORDER BY people DESC, replies DESC, t.user_id LIMIT 1""", p)

        # Парочка — лише якщо відповідали ОБИДВА, інакше це просто магніт.
        st.pair = _one(cur, f"""
            SELECT least(m.user_id, t.user_id) AS a, greatest(m.user_id, t.user_id) AS b, count(*) AS n
            {replies}
            GROUP BY 1, 2
            HAVING count(*) FILTER (WHERE m.user_id < t.user_id) > 0
               AND count(*) FILTER (WHERE m.user_id > t.user_id) > 0
            ORDER BY n DESC, a, b LIMIT 1""", p)

        # Найбільше дерево реплаїв дня. Корінь — повідомлення, чий «батько» не з
        # цього дня (або його немає): так суперечка, що почалась учора, теж рахується.
        st.dispute = _one(cur, """
            WITH RECURSIVE day AS (
                SELECT message_id, reply_to_message_id, user_id, text
                FROM messages WHERE chat_id = %(c)s AND ts_utc >= %(s)s AND ts_utc < %(e)s
            ), tree AS (
                SELECT d.message_id AS root, d.message_id, d.user_id, 1 AS depth
                FROM day d
                WHERE d.reply_to_message_id IS NULL
                   OR NOT EXISTS (SELECT 1 FROM day x WHERE x.message_id = d.reply_to_message_id)
                UNION ALL
                SELECT t.root, d.message_id, d.user_id, t.depth + 1
                FROM tree t JOIN day d ON d.reply_to_message_id = t.message_id
            )
            SELECT t.root AS message_id, count(*) AS msgs, count(DISTINCT t.user_id) AS people,
                   max(t.depth) AS depth, (SELECT text FROM day WHERE message_id = t.root) AS preview
            FROM tree t GROUP BY t.root ORDER BY msgs DESC, depth DESC, t.root LIMIT 1""", p)

        row = _one(cur, """
            SELECT count(*) AS photos,
                   count(*) FILTER (WHERE EXISTS (
                       SELECT 1 FROM photo_messages o
                       WHERE o.chat_id = ph.chat_id AND o.file_unique_id = ph.file_unique_id
                         AND o.ts_utc < ph.ts_utc)) AS bayans
            FROM photo_messages ph
            WHERE ph.chat_id = %(c)s AND ph.ts_utc >= %(s)s AND ph.ts_utc < %(e)s""", p)
        st.photos, st.bayans = row["photos"], row["bayans"]

        row = _one(cur, """
            SELECT coalesce(sum(count), 0) AS calls, count(*) FILTER (WHERE count > 0) AS people
            FROM panbot_limits WHERE chat_id = %(c)s AND date = %(day)s""", p)
        st.bot_calls, st.bot_callers = int(row["calls"]), row["people"]
        row = _one(cur, """
            SELECT coalesce(sum(fired_count), 0) AS n
            FROM bot_rules WHERE chat_id = %(c)s AND fired_day = %(day)s""", p)
        st.rule_fires = int(row["n"])

        ids = set()
        for nom in (st.talker, st.writer, st.favorite, st.quality, st.generous, st.magnet):
            if nom:
                ids.add(nom["user_id"])
        if st.pair:
            ids.update((st.pair["a"], st.pair["b"]))
        st.names = _names(cur, chat_id, ids)

    return st


def _names(cur, chat_id: int, user_ids: set) -> dict:
    """Останнє відоме імʼя кожної людини в цьому чаті."""
    if not user_ids:
        return {}
    cur.execute(
        """SELECT DISTINCT ON (user_id) user_id, full_name, username
           FROM chat_posts WHERE chat_id = %s AND user_id = ANY(%s)
           ORDER BY user_id, ts_utc DESC""",
        (chat_id, list(user_ids)),
    )
    names = {}
    for r in cur.fetchall():
        # Без «@»: @username у тексті — це згадка, і людина отримала б сповіщення.
        name = r["full_name"] or r["username"]
        if name:
            names[r["user_id"]] = name
    return names
