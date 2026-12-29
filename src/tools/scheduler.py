import html
import re
from datetime import datetime, time as dtime, timedelta, timezone
from telegram.constants import ParseMode
from telegram.ext import ContextTypes, Application

import src.tools.config as config
from src.tools.db import db_call, get_enabled_chat_ids, cleanup_old_data
from src.tools.utils import local_midnight_bounds, utc_ts
from src.daily_stats.digest import day_stats_block
from src.top_posts.digest import top_posts_block
from src.daily_cartoon.cartoon import enabled_for as cartoon_enabled, make_daily_cartoon, remember_cartoon
from src.traits.compose_traits import refresh_stale_user_traits

TELEGRAM_MESSAGE_LIMIT = 4096
# Підпис до фото — до 1024 символів видимого тексту (теги не рахуються).
TELEGRAM_CAPTION_LIMIT = 1024

# Час щоденного поста за Києвом.
DAILY_POST_TIME = dtime(23, 59)


def last_digest_bounds(now_local: datetime) -> tuple[datetime, datetime]:
    """Межі дня, про який був останній щоденний пост.

    Пост виходить о 23:59 про поточний день, тож до 23:59 це вчора, а з 23:59
    до півночі вже сьогодні. Без цього /summary_last_day, натиснутий одразу
    після поста, віддав би позавчорашній день.
    """
    now_local = now_local.astimezone(config.KYIV)
    if now_local.time() < DAILY_POST_TIME:
        now_local -= timedelta(days=1)
    return local_midnight_bounds(now_local)


async def send_daily_summary_to_chat(app: Application,
                                     chat_id: int,
                                     start_local: datetime,
                                     end_local: datetime):
    """Щоденний пост: «Цифри дня», топ постів за реакціями і карикатура дня.

    Текстовий підсумок тем від моделі тут більше не генеруємо: хто хоче
    його, кличе /summary_last_day (і там цифр дня немає — лише в цьому пості).
    """
    try:
        chat = await app.bot.get_chat(chat_id)
    except Exception as e:
        config.log.exception("Cannot get chat %s: %s", chat_id, e)
        return

    start_ts = utc_ts(start_local.astimezone(timezone.utc))
    end_ts = utc_ts(end_local.astimezone(timezone.utc))

    # Блоки незалежні: збій одного не має забирати інший.
    try:
        stats = await day_stats_block(chat, start_ts, end_ts, start_local.date().isoformat())
    except Exception as e:
        config.log.exception(f"Day stats failed for chat {chat_id}: {e}")
        stats = ""
    try:
        top = await top_posts_block(chat, start_ts, end_ts)
    except Exception as e:
        config.log.exception(f"Top posts failed for chat {chat_id}: {e}")
        top = ""

    blocks = [b for b in (stats, top) if b]
    if not blocks:
        # Тихий день без реакцій: «сьогодні нічого не було» щовечора — шум.
        config.log.info(f"Daily post: у чаті {chat_id} за день нема що показати, пост пропущено")
        return

    def compose(parts, comment=""):
        head = f"<b>#Підсумки_дня — {start_local.date():%d.%m.%Y}</b>\n\n"
        if comment:
            head += f"<i>{html.escape(comment)}</i>\n\n"
        return (
            head + "\n\n".join(parts) + "\n\n"
            "<i>Повний підсумок дня — /summary_last_day</i>"
        )

    cartoon = await make_daily_cartoon(chat.id, start_ts, end_ts) if cartoon_enabled(chat.id) else None
    if cartoon is not None:
        caption = fit_caption(compose, stats, top, cartoon.caption)
        try:
            post = await app.bot.send_photo(
                chat_id=chat.id, photo=cartoon.image, caption=caption, parse_mode=ParseMode.HTML,
            )
        except Exception as e:
            # Без поста день не лишаємо: нижче вийде звичайний текст.
            config.log.exception(f"Daily post: фото з карикатурою не пішло в чат {chat_id}: {e}")
        else:
            await remember_cartoon(chat.id, post.message_id, utc_ts(post.date), cartoon)
            return

    text = compose(blocks)
    if len(text) > TELEGRAM_MESSAGE_LIMIT and top:
        config.log.warning(f"Daily post: у чаті {chat_id} задовгий, цифри дня пропущено")
        text = compose([top])
    await app.bot.send_message(
        chat_id=chat.id,
        text=text,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


def visible_length(text: str) -> int:
    """Скільки символів побачить Telegram: без тегів, у UTF-16 (емодзі — 2)."""
    plain = html.unescape(re.sub(r"<[^>]+>", "", text))
    return len(plain.encode("utf-16-le")) // 2


def fit_caption(compose, stats: str, top: str, comment: str) -> str:
    """Підпис до фото в межах ліміту. Жертвуємо по черзі: нижніми рядками цифр
    (баяни, бот — другорядне), рештою цифр, коментарем; топ лишається до кінця."""
    stat_lines = stats.split("\n") if stats else []
    candidates = []
    # Заголовок «Цифри дня» і пульс (перші два рядки) — найменше, що варто показувати.
    for keep in range(len(stat_lines), 1, -1):
        candidates.append(([b for b in ("\n".join(stat_lines[:keep]), top) if b], comment, keep))
    if top:
        candidates += [([top], comment, 0), ([top], "", 0)]
    for parts, note, keep in candidates:
        text = compose(parts, note)
        if visible_length(text) <= TELEGRAM_CAPTION_LIMIT:
            if keep < len(stat_lines):
                config.log.info(f"Daily post: у підпис влізло {keep} з {len(stat_lines)} рядків цифр")
            return text
    return compose([], comment)


async def send_all_summaries_job(context: ContextTypes.DEFAULT_TYPE):
    app = context.application
    chat_ids = await db_call(get_enabled_chat_ids)

    # Filter chat_ids to only include those that are configured for AI providers
    configured_chat_ids = [cid for cid in chat_ids if cid in config.ALLOWED_CHAT_IDS]

    if not configured_chat_ids:
        config.log.info("No enabled and configured chats to summarize.")
        return

    now_local = datetime.now(tz=config.KYIV)
    start_local, end_local = local_midnight_bounds(now_local)
    for cid in configured_chat_ids:
        await send_daily_summary_to_chat(app, cid, start_local, end_local)

    config.log.info(f"Daily summaries sent to {len(configured_chat_ids)} chats")


async def cleanup_db_job(context: ContextTypes.DEFAULT_TYPE):
    config.log.info("Starting scheduled database cleanup...")
    await db_call(cleanup_old_data, config.DB_RETENTION_DAYS)


async def refresh_traits_job(context: ContextTypes.DEFAULT_TYPE):
    """Оновлює профілі користувачів, старші за TRAITS_REFRESH_DAYS.

    Джоб щоденний, але кожен окремий профіль оновлюється раз на місяць:
    так місячна вартість розмазується рівномірно, а не падає одним піком.
    """
    config.log.info("Starting scheduled traits refresh...")
    await refresh_stale_user_traits()


def schedule_daily(app: Application):
    app.job_queue.run_daily(
        send_all_summaries_job,
        time=DAILY_POST_TIME.replace(tzinfo=config.KYIV),
        name="daily_summary_all",
    )
    config.log.info(f"Daily job scheduled for {DAILY_POST_TIME:%H:%M}, {config.TZ}")

    # Schedule database cleanup at 04:00 AM Kyiv time
    cleanup_hour = 4
    app.job_queue.run_daily(
        cleanup_db_job,
        time=dtime(cleanup_hour, 0, tzinfo=config.KYIV),
        name="db_cleanup"
    )
    config.log.info(f"Database cleanup job scheduled for {cleanup_hour:02d}:00, {config.TZ}")

    # Після прибирання: працюємо вже по підчищеній таблиці messages.
    traits_hour = 5
    app.job_queue.run_daily(
        refresh_traits_job,
        time=dtime(traits_hour, 0, tzinfo=config.KYIV),
        name="traits_refresh",
    )
    config.log.info(
        f"Traits refresh job scheduled for {traits_hour:02d}:00, {config.TZ} "
        f"(profile TTL: {config.TRAITS_REFRESH_DAYS} days)"
    )
