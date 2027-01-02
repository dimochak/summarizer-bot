"""Банка: перевірка кожного поста в чатах PanBot і відповідь на баян.

Перевірка йде фоном: Decisions, ембединг і завантаження прев'ю — це до
кількох секунд, а Telegram-оновлення бот обробляє по черзі. Водночас пости
одного чату перевіряємо строго по одному: двоє часто пересилають ту саму
новину з різницею в секунди, і другий має побачити вже записаний перший.
"""
import asyncio
import html
from datetime import timezone

from telegram import Chat, Message, Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

import src.tools.config as config
from src.banka import media, news
from src.panbot.engine.core import PanBotEngine
from src.panbot.formatting import format_telegram_html
from src.panbot.helpers import get_traits_block
from src.top_posts.tracking import post_kind
from src.tools.db import (
    add_message,
    add_news_item,
    db_call,
    get_custom_role,
    get_duplicate_photo_message_id,
    photos_with_hash,
    recent_news_items,
    set_photo_hash,
)
from src.tools.utils import message_link, utc_ts

log = config.log

NEAR_PHOTO_COMPARE_LIMIT = 3
# GroupAnonymousBot (анонімний адмін) і Channel_Bot (пост від імені каналу).
ANONYMOUS_SENDER_IDS = frozenset({1087968824, 136817688})

_locks: dict[int, asyncio.Lock] = {}
_engine: PanBotEngine | None = None


def _panbot() -> PanBotEngine:
    global _engine
    if _engine is None:
        _engine = PanBotEngine(debug=config.LANGCHAIN_DEBUG)
    return _engine


async def on_banka(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    chat = update.effective_chat
    if msg is None or chat is None or chat.id not in config.PANBOT_CHAT_IDS:
        return
    if msg.from_user is None:
        return
    # Анонімний адмін чи пост від імені каналу: автора не знати, тож баян не
    # відрізнити від самоповтору й нема кого тегнути. Але такий пост може бути
    # оригіналом для наступних, тому запам'ятовуємо його без відповіді.
    record_only = msg.from_user.id in ANONYMOUS_SENDER_IDS
    if getattr(msg.from_user, "is_bot", False) and not record_only:
        return
    context.application.create_task(_process(context.bot, msg, chat, record_only), update=update)


async def _process(bot, msg: Message, chat: Chat, record_only: bool = False) -> None:
    lock = _locks.setdefault(chat.id, asyncio.Lock())
    async with lock:
        try:
            await check_message(bot, msg, chat, record_only=record_only)
        except Exception as e:
            log.exception(f"Banka: перевірка msg {msg.message_id} у чаті {chat.id} впала: {e}")


def _ts(msg: Message) -> int:
    date = msg.date
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    return utc_ts(date.astimezone(timezone.utc))


async def check_message(bot, msg: Message, chat: Chat, record_only: bool = False) -> None:
    """record_only: лише хеш картинки й запис новини, без пошуку оригіналу й банки."""
    user_id = msg.from_user.id
    replied = False
    media_hash: int | None = None

    sizes = media.photo_sizes(msg)
    if sizes is not None:
        hash_size, compare_size = sizes
        # Той самий ідентифікатор, що пише on_photo: найбільше фото або сам документ.
        file_unique_id = msg.photo[-1].file_unique_id if msg.photo else msg.document.file_unique_id
        original = None if record_only else await db_call(
            get_duplicate_photo_message_id,
            chat.id,
            file_unique_id,
            exclude_message_id=msg.message_id,
            user_id=user_id,
        )
        if original:
            log.info(f"Banka: msg {msg.message_id} — той самий файл картинки, що в {original}")
            await send_banka(msg, chat, original, "картинка")
            replied = True
        media_hash = await _hash(bot, hash_size.file_id)
        if media_hash is not None:
            await db_call(set_photo_hash, chat.id, msg.message_id, media_hash, compare_size.file_id)
            if not replied and not record_only:
                original = await _near_duplicate_photo(bot, msg, chat, media_hash, compare_size.file_id)
                if original:
                    if config.BANKA_IMAGE_NEAR_REPLY:
                        await send_banka(msg, chat, original, "картинка")
                        replied = True
                    else:
                        log.info(
                            f"Banka: msg {msg.message_id} — схожа картинка {original}, "
                            f"лише в лог (BANKA_IMAGE_NEAR_REPLY вимкнено)"
                        )
    else:
        thumb = media.thumbnail_of(msg)
        if thumb is not None:
            media_hash = await _hash(bot, thumb.file_id)

    await _check_news(bot, msg, chat, media_hash, skip_reply=replied or record_only)


async def _hash(bot, file_id: str) -> int | None:
    try:
        return media.dhash(await media.download(bot, file_id))
    except Exception as e:
        log.warning(f"Banka: не вдалось порахувати хеш картинки: {e}")
        return None


async def _near_duplicate_photo(bot, msg: Message, chat: Chat, media_hash: int, file_id: str) -> int | None:
    """Та сама картинка, перезбережена чи стиснута: хеш відбирає, Decisions підтверджує."""
    since = _ts(msg) - config.BANKA_IMAGE_LOOKBACK_DAYS * 86400
    rows = await db_call(photos_with_hash, chat.id, since, msg.message_id)
    close = sorted(
        (r for r in rows if media.distance(r["phash"], media_hash) <= config.BANKA_IMAGE_HASH_DISTANCE),
        key=lambda r: (media.distance(r["phash"], media_hash), r["ts_utc"]),
    )
    if not close:
        return None
    # Самоповтор — не баян, і вдруге за те саме людину не підколюємо.
    if any(r["user_id"] == msg.from_user.id for r in close):
        return None
    nearest = close[0]
    bits = media.distance(nearest["phash"], media_hash)
    if bits <= config.BANKA_IMAGE_SURE_DISTANCE:
        log.info(f"Banka: msg {msg.message_id} vs {nearest['message_id']} — хеш відрізняється на {bits} біт, та сама")
        return nearest["message_id"]
    new_bytes = await media.download(bot, file_id)
    for row in close[:NEAR_PHOTO_COMPARE_LIMIT]:
        if not row["hash_file_id"]:
            continue
        try:
            old_bytes = await media.download(bot, row["hash_file_id"])
            p = await media.same_picture_probability(new_bytes, old_bytes)
        except Exception as e:
            log.warning(f"Banka: не вдалось порівняти картинки {msg.message_id} і {row['message_id']}: {e}")
            continue
        log.info(
            f"Banka: msg {msg.message_id} vs {row['message_id']} — хеш відрізняється на "
            f"{media.distance(row['phash'], media_hash)} біт, p(та сама)={p:.2f}"
        )
        if media.is_same(p):
            return row["message_id"]
    return None


async def _screenshot_text(bot, msg: Message, chat: Chat) -> str:
    """Текст допису, якщо картинка — скрін новини; інакше ""."""
    size = media.read_size(msg)
    if size is None:
        return ""
    try:
        text = await media.screenshot_text(await media.download(bot, size.file_id), chat.id)
    except Exception as e:
        log.warning(f"Banka: не вдалось прочитати скрін msg {msg.message_id}: {e}")
        return ""
    if text:
        log.info(f"Banka: msg {msg.message_id} — скрін допису, {len(text)} символів")
    return text


async def _check_news(bot, msg: Message, chat: Chat, media_hash: int | None, skip_reply: bool) -> None:
    text = msg.text or msg.caption
    kind = post_kind(msg) or "text"
    has_media = kind != "text"
    channel = news.from_channel(msg)
    screenshot = False
    if not news.is_candidate(text, has_media=has_media, forwarded_from_channel=channel):
        # Скрін допису з підписом «краса ж»: уся новина — на самій картинці.
        if (text or "").lstrip().startswith("/"):
            return
        shot = await _screenshot_text(bot, msg, chat)
        caption = (text or "").strip()
        text = f"{caption}\n\n{shot}" if caption and shot else shot
        if not news.is_candidate(text, has_media=True, forwarded_from_channel=False):
            return
        screenshot = True

    if channel or screenshot:
        # Скрін чужого допису — той самий репост, що й пересилання з каналу.
        # Класифікатор тут шкодить: особистий допис депутатки з каналу він
        # новиною не вважає (p=0.0), хоч у чаті це саме переслана новина.
        p_news = 1.0
    else:
        try:
            p_news = await news.news_probability(text)
        except Exception as e:
            log.warning(f"Banka: класифікатор новин недоступний для msg {msg.message_id}: {e}")
            return
    if p_news < config.BANKA_NEWS_MIN_PROBABILITY:
        return

    ts = _ts(msg)
    try:
        embedding = await news.embed(text)
    except Exception as e:
        # Без вектора лишаються посилання й прев'ю — краще, ніж не записати новину зовсім.
        log.warning(f"Banka: ембединг недоступний для msg {msg.message_id}: {e}")
        embedding = None
    post = news.Post(
        message_id=msg.message_id,
        user_id=msg.from_user.id,
        ts_utc=ts,
        kind=kind,
        text=text,
        urls=news.extract_urls(text),
        media_hash=media_hash,
        embedding=embedding,
        reply_to_message_id=msg.reply_to_message.message_id if msg.reply_to_message else None,
    )
    since = ts - config.BANKA_WINDOW_HOURS * 3600
    recent = [news.Post.from_row(r) for r in await db_call(recent_news_items, chat.id, since)]
    log.info(
        f"Banka: msg {msg.message_id} — новина (p={p_news:.2f}{', з каналу' if channel else ''}"
        f"{', скрін' if screenshot else ''}), "
        f"порівнюю з {len(recent)}"
    )

    verdict = None
    if not skip_reply:
        try:
            verdict = await news.find_original(post, recent)
        except Exception as e:
            log.warning(f"Banka: суддя недоступний для msg {msg.message_id}: {e}")

    # Записуємо кожну новину, а не лише баяни: інакше першоджерело не знайдеться.
    await db_call(
        add_news_item,
        chat.id, post.message_id, post.user_id, post.ts_utc, post.kind, post.text,
        post.urls, post.media_hash, post.embedding, post.reply_to_message_id,
    )
    if verdict is not None:
        await send_banka(msg, chat, verdict.original.message_id, "новина")


def mention(user) -> str:
    """Тег, що надсилає людині сповіщення, навіть якщо в неї немає @username."""
    return f'<a href="tg://user?id={user.id}">{html.escape(user.full_name or "автор")}</a>'


async def send_banka(msg: Message, chat: Chat, original_message_id: int, what: str) -> None:
    """Саркастична відповідь на баян. Без історії чату: для підколки досить
    ролі бота, профілю автора й посилання, а 14k токенів переписки коштували
    ~$0.04 за відповідь замість ~$0.006."""
    from src.tools.handlers import CREATOR_USER_ID  # handlers тягне за собою весь бот

    user = msg.from_user
    custom_role = await db_call(get_custom_role, chat.id)
    traits = await db_call(get_traits_block, user.id)
    link = message_link(chat, original_message_id)
    subject = "Ця картинка вже була" if what == "картинка" else "Цю новину вже скидали"
    prompt = (
        f"{subject} ось тут: {link}\n"
        "Це 'банка' (баян)! Дай іронічно-саркастичний коментар, ОБОВ'ЯЗКОВО встав посилання на оригінал "
        f"у свій текст та нагадай про посилання на банку для донатів: {config.BANKA_JAR_URL}"
    )
    response = await _panbot().generate_response(
        message=msg,
        quoted_block="",
        traits_block=traits,
        user_name=user.full_name,
        user_message=prompt,
        custom_role=custom_role,
        is_creator=user.id == CREATOR_USER_ID,
        history=[],
    )
    bot_message = await msg.reply_text(
        f"{mention(user)}, банка! 🫙\n{format_telegram_html(response)}",
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    log.info(f"Banka: відповідь {bot_message.message_id} на msg {msg.message_id} ({what}, оригінал {original_message_id})")
    await db_call(
        add_message,
        chat.id,
        bot_message.message_id,
        config.BOT_USER_ID,
        None,
        "PanBot",
        response,
        msg.message_id,
        _ts(bot_message),
    )
