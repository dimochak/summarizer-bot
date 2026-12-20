"""Блок «Цифри дня» для щоденного поста #Підсумки_дня.

Лише в щоденному пості о 23:59: /summary_now його не показує.
"""
from datetime import datetime, timezone
from html import escape

import src.tools.config as config
from src.daily_stats.stats import DayStats, collect_day_stats
from src.tools.db import db_call
from src.tools.utils import message_link
from src.voice.render import plural_uk

# У тихий день номінації вироджуються («балакун: 3 повідомлення»).
MIN_POSTS = 30
# Менші «рекорди» — шум, а не новина.
MIN_PAIR_REPLIES = 5
MIN_DISPUTE_MESSAGES = 10
PREVIEW_CHARS = 60
MIN_PREVIEW_WORDS = 3


def _n(n: int, one: str, few: str, many: str) -> str:
    return f"{n} {plural_uk(n, one, few, many)}"


def _thousands(n: int) -> str:
    return f"{n / 1000:.1f}k".replace(".0k", "k") if n >= 1000 else str(n)


def _link(chat, message_id: int, text: str) -> str:
    return f'<a href="{message_link(chat, message_id)}">{text}</a>'


def format_day_stats(chat, st: DayStats) -> str:
    if st.posts < MIN_POSTS:
        return ""

    def who(user_id) -> str | None:
        name = st.names.get(user_id)
        return escape(name) if name else None

    pulse = f"💬 {_n(st.posts, 'повідомлення', 'повідомлення', 'повідомлень')} від {_n(st.people, 'людини', 'людей', 'людей')}"
    if st.week_avg:
        delta = round((st.posts / st.week_avg - 1) * 100)
        pulse += f" ({delta:+d}% до тижня)".replace("-", "−") if delta else " — як зазвичай"
    lines = ["<b>📊 Цифри дня</b>", pulse]
    if st.record:
        lines.append("🏆 Рекорд за 30 днів!")

    if st.peak and st.peak["n"] >= 10:
        at = datetime.fromtimestamp(st.peak["slot_utc"], tz=timezone.utc).astimezone(config.KYIV)
        lines.append(f"🔥 Пік: {_link(chat, st.peak['message_id'], f'{at:%H:%M}')} — {st.peak['n']} за 10 хв")

    talker = st.talker and who(st.talker["user_id"])
    writer = st.writer and st.writer["chars"] and who(st.writer["user_id"])
    if talker:
        msgs = _n(st.talker["n"], "повідомлення", "повідомлення", "повідомлень")
        if writer and st.writer["user_id"] == st.talker["user_id"]:
            # Найчастіше це одна людина — тоді один рядок замість двох.
            lines.append(f"🗣 Балакун і Лев Толстой: {talker} — {msgs}, {_thousands(st.writer['chars'])} символів")
            writer = None
        else:
            lines.append(f"🗣 Балакун: {talker} — {msgs}")
    if writer:
        lines.append(f"📜 Лев Толстой: {writer} — {_thousands(st.writer['chars'])} символів")

    if st.favorite and (name := who(st.favorite["user_id"])):
        lines.append(f"❤️ Улюбленець публіки: {name} — {_n(st.favorite['got'], 'реакція', 'реакції', 'реакцій')}")
    # Якщо «якість» дістається тому ж, хто вже улюбленець, рядок нічого не додає.
    if st.quality and st.quality["user_id"] != (st.favorite or {}).get("user_id"):
        if name := who(st.quality["user_id"]):
            ratio = st.quality["got"] / st.quality["posts"]
            lines.append(f"💎 Якість, а не кількість: {name} — {ratio:.1f} реакції на пост")
    if st.generous and (name := who(st.generous["user_id"])):
        lines.append(f"🤲 Щедра душа: {name} — {_n(st.generous['n'], 'реакція', 'реакції', 'реакцій')} іншим")

    if st.magnet and (name := who(st.magnet["user_id"])):
        lines.append(
            f"🧲 Магніт реплаїв: {name} — відповідали {_n(st.magnet['people'], 'людина', 'людини', 'людей')}"
        )
    if st.pair and st.pair["n"] >= MIN_PAIR_REPLIES:
        a, b = who(st.pair["a"]), who(st.pair["b"])
        if a and b:
            lines.append(f"👯 Парочка дня: {a} × {b} — {_n(st.pair['n'], 'репліка', 'репліки', 'реплік')}")

    if st.dispute and st.dispute["msgs"] >= MIN_DISPUTE_MESSAGES:
        preview = " ".join((st.dispute["preview"] or "").split())
        if len(preview) > PREVIEW_CHARS:
            preview = preview[:PREVIEW_CHARS].rstrip() + "…"
        # Перше повідомлення — не завжди тема: буває підпис пересланого поста
        # («Source ✤ Via») чи «ахах». Тоді лише посилання.
        words = sum(any(ch.isalpha() for ch in w) for w in preview.split())
        title = f"«{escape(preview)}»" if words >= MIN_PREVIEW_WORDS else "тут"
        lines.append(
            f"⚔️ Суперечка дня: {_link(chat, st.dispute['message_id'], title)} — "
            f"{_n(st.dispute['msgs'], 'повідомлення', 'повідомлення', 'повідомлень')}, "
            f"{_n(st.dispute['people'], 'учасник', 'учасники', 'учасників')}"
        )

    if st.photos:
        if st.bayans:
            lines.append(f"♻️ Баянів: {st.bayans} з {_n(st.photos, 'фото', 'фото', 'фото')}")
        else:
            lines.append(f"♻️ Жодного баяна на {_n(st.photos, 'фото', 'фото', 'фото')}")

    if st.bot_calls:
        bot = (
            f"🤖 Ботяндру смикали {_n(st.bot_calls, 'раз', 'рази', 'разів')}"
            f" ({_n(st.bot_callers, 'людина', 'людини', 'людей')})"
        )
        if st.rule_fires:
            bot += f", правила спрацювали {_n(st.rule_fires, 'раз', 'рази', 'разів')}"
        lines.append(bot)

    return "\n".join(lines)


async def day_stats_block(chat, start_ts_utc: int, end_ts_utc: int, day: str) -> str:
    st = await db_call(collect_day_stats, chat.id, start_ts_utc, end_ts_utc, day, config.BOT_USER_ID)
    return format_day_stats(chat, st)
