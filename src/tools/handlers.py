import asyncio
import os
import random
from datetime import datetime, timezone, time as dtime

from telegram import Update, Chat, Message
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

import src.tools.config as config
from src.tools.db import (
    db_call,
    ensure_chat_record,
    set_summaries_enabled,
    is_summaries_enabled,
    add_message,
    upsert_photo_message,
    get_panbot_usage,
    increment_panbot_usage,
    is_bot_message,
    get_custom_role,
    set_custom_role
)
from src.agent.graph import format_context, gather_facts, needs_tools
from src.draw.handler import (
    handle_draw,
    has_image,
    is_draw_ask,
    is_draw_request,
    is_edit_request,
    previous_drawing,
)
from src.panbot.engine.core import PanBotEngine
from src.panbot.engine.summary import SummaryEngine
from src.panbot.helpers import (
    RICH_KIND,
    rich_text,
    media_kind,
    message_body,
    replied_record,
    BOT_TRIGGERS,
    should_reply,
    check_summary_request,
    get_quoted_block,
    get_traits_block,
)
from src.panbot.formatting import format_telegram_html
from src.panbot.models import ReplyDecision
from src.panbot.vision import fetch_image
from src.panbot.exceptions import SarcasmLimitExceeded
from src.reactions.react import schedule_reaction
from src.rules.commands import handle_rule_command
from src.rules.matcher import schedule_rules
from src.save.handler import SAVE_PATTERN
from src.voice.reply import schedule_voice
from src.summarizer.summarizer import summarize_day
from src.tools.scheduler import last_digest_bounds
from src.tools.utils import utc_ts

INITIAL_PLACEHOLDERS = [
    "⏳ Окей, я подивлюся, що ви там набазікали. Тільки не очікуйте нічого геніального.",
    "🧐 Викликали? Навіщо? Ну добре, зараз спробую знайти хоч одну розумну думку у вашому чаті.",
    "🤖 Запускаю аналіз вашого словесного потоку. Не заздрю собі.",
    "⏳ Зараз, зараз, дай переварити все це сміття, що ви називаєте розмовою.",
    "🙄 Дайте вгадаю: знову флейм про те, хто кращий у своїй справі?",
    "😴 О, ще одна порція ваших 'глибоких' роздумів. Зараз розберемося.",
    "🤦‍♂️ Підсумки дня від людей, які не можуть підсумувати власні думки.",
    "⌛ Терплячка лопнула, але я все одно спробую знайти сенс у цьому хаосі.",
    "🎭 Драматичні повороти сюжету! Хто сьогодні кого образив?",
    "🔍 Шукаю інтелект у вашому чаті. Поки безрезультатно.",
    "🤷‍♀️ Ну що, знову будемо робити вигляд, що це була змістовна дискусія?",
    "📊 Статистика дня: 90% емоцій, 10% фактів. Як завжди.",
    "🎪 Цирк приїхав! Зараз подивимося, хто сьогодні був головним клоуном.",
    "😅 Ваш рівень аргументації стабільно вражає. У негативному сенсі.",
    "🤏 Спробую видавити хоч краплину мудрості з цього океану словесного спаму.",
    "🎯 Цікаво, скільки разів ви сьогодні минули суть повз вуха?",
]

panbot_engine = PanBotEngine(debug=config.LANGCHAIN_DEBUG)
summary_engine = SummaryEngine()


async def _react(message: Message, emoji: str) -> None:
    try:
        await message.set_reaction(emoji)
    except Exception as e:
        # Чат міг обмежити набір реакцій — тоді просто мовчимо.
        config.log.warning(f"PanBot: не вдалось поставити реакцію {emoji}: {e}")


async def should_reply_with_agent(message: Message) -> ReplyDecision | None:
    if not await db_call(should_reply, message):
        return None

    raw_text = message.text or message.caption or ""
    text = raw_text.lower()
    has_trigger = any(trigger in text for trigger in BOT_TRIGGERS)

    reply_to_text = None
    is_reply_to_bot = False
    if getattr(message, "reply_to_message", None):
        reply_to_text = message.reply_to_message.text or message.reply_to_message.caption or ""
        chat_id = message.chat.id if getattr(message, "chat", None) else None
        reply_to_id = message.reply_to_message.message_id
        if chat_id and reply_to_id:
            is_reply_to_bot = await db_call(is_bot_message, chat_id, reply_to_id)

    try:
        return await panbot_engine.should_reply_by_agent(
            message=message,
            user_message=raw_text,
            reply_to_text=reply_to_text,
            is_reply_to_bot=is_reply_to_bot,
            has_trigger=has_trigger,
        )
    except Exception as e:
        config.log.exception("Reply agent failed, fallback to should_reply: %s", e)
        return ReplyDecision(reply=True)

FALLBACK_RESPONSES = [
    "О, у мене технічні проблеми! Як символічно для нашого розмови 🙄",
    "Мій штучний інтелект відмовляється працювати з таким рівнем запитань 🤖",
    "Вибачте, але моя іронія зараз на технічному обслуговуванні ⚙️",
    "Схоже, навіть комп'ютери можуть втомлюватися від людської нелогічності 😴",
    "Error 404: Сарказм не знайдено. Спробуйте розумніше питання 🔍",
]

CREATOR_USER_ID = 229953580
CUSTOM_ROLE_TRIGGER = "ботяндра, твоя нова роль"

# Скільки чекати, перш ніж показати, що бот працює. Звичайна відповідь
# укладається в кілька секунд, а пошук в інтернеті з читанням сторінки —
# це десятки, і мовчання весь цей час виглядає як «бот завис».
PLACEHOLDER_AFTER_SECONDS = float(os.getenv("PLACEHOLDER_AFTER_SECONDS", "5"))

THINKING_PLACEHOLDERS = [
    "🔍 Зараз, зараз... Полізу в інтернет, бо своїх мізків не вистачає на таке.",
    "🌐 О, ви хочете, щоб я ще й гуглив за вас? Ну добре, чекайте...",
    "🕵️ Йду шукати. Якщо не повернусь — шукайте мене в кеші Google.",
    "📡 Підключаюсь до всесвітньої павутини. Павуки вже чекають.",
    "🧠 Мої нейрони перенаправляються назовні. Тримайтесь.",
    "⏳ Копаюсь. Це довше, ніж ваше питання того вартує.",
]


async def _respond_with_progress(message: Message) -> tuple[str, Message | None]:
    """Готує відповідь і показує плейсхолдер, ЯКЩО вона забарилась.

    Плейсхолдер не шлеться завжди: більшість реплік готові за кілька секунд,
    і зайве повідомлення в чаті було б шумом. Він зʼявляється тільки тоді,
    коли агент справді пішов у мережу.
    """
    task = asyncio.create_task(get_panbot_response(message))
    done, _ = await asyncio.wait({task}, timeout=PLACEHOLDER_AFTER_SECONDS)

    placeholder = None
    if not done:
        try:
            placeholder = await message.reply_text(random.choice(THINKING_PLACEHOLDERS))
        except Exception as e:
            # Не змогли показати плейсхолдер — не привід втрачати відповідь.
            config.log.warning(f"Could not send placeholder: {e}")

    return await task, placeholder


async def _send_or_edit(message: Message, placeholder: Message | None, text: str, **kwargs):
    """Редагує плейсхолдер, якщо він є, інакше відповідає новим повідомленням."""
    if placeholder is not None:
        return await placeholder.edit_text(text, **kwargs)
    return await message.reply_text(text, **kwargs)


def _append_quota_notice(response: str, remaining: int) -> str:
    """Попереджає про вичерпання денної норми на останніх спробах."""
    if remaining > 1:
        return response
    if remaining <= 0:
        return response + (
            "\n\n⚠️ Це ваша остання спроба поспілкуватись зі мною на сьогодні. "
            "Адьйос, пасажири!"
        )
    return response + f"\n\n💡 У вас залишилося {remaining} спроб на сьогодні."


async def get_panbot_response(message: Message) -> str:
    user_id = message.from_user.id if message.from_user else 0
    chat_id = message.chat.id
    today = datetime.now(tz=config.KYIV).date().isoformat()
    daily_limit = config.MESSAGES_PER_USER

    current_usage = await db_call(get_panbot_usage, user_id, chat_id, today)
    if current_usage >= daily_limit:
        raise SarcasmLimitExceeded(
            f"Ви вже вичерпали свою денну норму сарказму ({daily_limit} разів). "
            f"Спробуйте завтра, можливо, до того часу ваші питання стануть розумнішими! 🙄"
        )

    # Фото з підписом «ботяндра, …» — теж виклик, і питання тоді в підписі.
    user_message = message.text or message.caption or ""
    user_name = message.from_user.full_name if message.from_user else "Невідомий пасажир"

    # Спроба вважається витраченою лише тоді, коли користувач отримав
    # осмислену відповідь. Технічний збій квоту не з'їдає.
    charge_quota = True

    summary_match = check_summary_request(user_message)
    if summary_match:
        try:
            response = await summary_engine.get_summary(
                chat_id=chat_id,
                request_type=summary_match["type"],
                value=summary_match["value"],
            )
        except Exception as e:
            config.log.exception("Error handling summary request: %s", e)
            response = "Не зміг підсумувати ваші бредні, спробуйте пізніше 🙄"
            charge_quota = False
    else:
        quoted_block = get_quoted_block(message)
        traits_block = await db_call(get_traits_block, user_id)
        is_creator = user_id == CREATOR_USER_ID

        if is_creator and user_message.lower().startswith(CUSTOM_ROLE_TRIGGER):
            new_role = user_message[len(CUSTOM_ROLE_TRIGGER):].strip()
            await db_call(set_custom_role, chat_id, new_role or None)
            response = (
                f"Слухаюсь, батьку! Тепер моя роль: {new_role}"
                if new_role
                else "Слухаюсь, батьку! Кастомну роль скинуто до стандартної."
            )
            new_count = await db_call(increment_panbot_usage, user_id, chat_id, today)
            return _append_quota_notice(response, daily_limit - new_count)

        custom_role = await db_call(get_custom_role, chat_id)

        # Картинка з самого виклику або з повідомлення, на яке відповідають.
        image = await fetch_image(message)

        # Етап 1 — збір фактів інструментами, без персони.
        # Етап 2 (нижче) надає їм голос. Розділення тримає сарказм живим:
        # у tool-calling циклі фінальний текст моделі дрейфує в бік
        # нейтрального асистента.
        # Одна історія на обидва етапи. Агент без неї не розумів посилань:
        # на «скільки лейка коштує» у відповідь на пораду Leica Disto D2 він
        # шукав ціни садових лійок.
        history = await panbot_engine.load_history(message)

        facts_block = ""
        if chat_id in config.AGENT_CHAT_IDS:
            try:
                # Спершу дешеве рішення, чи агент узагалі потрібен: здебільшого ні.
                context = format_context(history)
                if await needs_tools(user_message, context, image):
                    facts_block = await gather_facts(
                        chat_id, user_message, image=image, context=context
                    )
            except Exception as e:
                # Агент — доповнення, а не умова відповіді: без фактів бот
                # просто відповість як раніше.
                config.log.exception("Agent fact-gathering failed: %s", e)

        try:
            config.log.info(f"Generating response for chat {chat_id}")
            response = await panbot_engine.generate_response(
                message=message,
                quoted_block=quoted_block,
                traits_block=traits_block,
                user_name=user_name,
                user_message=user_message,
                custom_role=custom_role,
                is_creator=is_creator,
                facts_block=facts_block,
                image=image,
                history=history,
            )
        except Exception as e:
            config.log.exception("Error generating response: %s", e)
            response = random.choice(FALLBACK_RESPONSES)
            charge_quota = False

    if not charge_quota:
        return response

    new_count = await db_call(increment_panbot_usage, user_id, chat_id, today)
    return _append_quota_notice(response, daily_limit - new_count)


async def _panbot_reply(msg: Message, chat: Chat) -> bool:
    """Вирішує, чи відповідати на виклик, і відповідає.

    Спільне для тексту й фото з підписом: інакше «ботяндра, що тут написано?»
    підписом до картинки лишався б без відповіді. Повертає False, якщо бота
    взагалі не кликали — тоді повідомлення йде на перевірку правил.
    """
    reply_decision = await should_reply_with_agent(msg)
    if reply_decision is None:
        return False

    # «Ботяндра, намалюй…» — окремий шлях: відповідь картинкою, свої ліміти.
    # Класифікатор тут не питаємо: прохання намалювати — завжди виклик.
    # З картинкою (своєю чи в реплаї, зокрема на малюнок бота) — правка навіть
    # без «намалюй»: «прибери фон», «а тепер з котом». Питання про картинку
    # («що тут написано?») класифікатор лишає звичайній відповіді.
    # Без наказової форми («можеш намалювати…», «зроби картинку») вирішує
    # Decisions — лише коли в тексті є слово про картинку.
    if chat.id in config.IMAGE_CHAT_IDS:
        text = msg.text or msg.caption
        draw = is_draw_request(text)
        previous = None
        if not draw and has_image(msg):
            previous = await previous_drawing(msg)
            draw = await is_edit_request(msg, previous)
        if not draw:
            draw = await is_draw_ask(text)
        if draw:
            if previous is None and has_image(msg):
                previous = await previous_drawing(msg)
            await handle_draw(msg, previous=previous)
            return True

    if not reply_decision.reply:
        # Замість текстової «іронічної відмови» — лише реакція. Готові
        # фрази-відмови були однакові на будь-що й часто виходили не в тему.
        await _react(msg, reply_decision.reaction)
        return True

    placeholder = None
    try:
        response, placeholder = await _respond_with_progress(msg)
        # Ensure response is a string before replying and storing
        response_str = str(response) if response is not None else ""
        formatted_response = format_telegram_html(response_str)
        bot_message = await _send_or_edit(
            msg, placeholder, formatted_response, parse_mode=ParseMode.HTML
        )
        bot_ts = bot_message.date
        if bot_ts.tzinfo is None:
            bot_ts = bot_ts.replace(tzinfo=timezone.utc)
        await db_call(
            add_message,
            chat.id,
            bot_message.message_id,
            config.BOT_USER_ID,
            None,
            "PanBot",
            response_str,
            msg.message_id,
            utc_ts(bot_ts.astimezone(timezone.utc)),
        )

    except SarcasmLimitExceeded as e:
        # Плейсхолдер уже міг вилетіти — тоді правимо його, а не лишаємо
        # висіти з «шукаю…» назавжди.
        await _send_or_edit(msg, placeholder, str(e))

    except Exception as e:
        config.log.exception(f"Error in PanBot response: {e}")
        await _send_or_edit(
            msg,
            placeholder,
            "Щось пішло не так з моїм сарказмом... "
            "Можливо, ваше питання було занадто складним для мого штучного інтелекту 🤖",
        )

    return True


async def _call_or_rules(context, msg: Message, chat: Chat) -> None:
    """Явний виклик — звичайна відповідь; інакше — перевірка правил у фоні.

    Команди правил перехоплюємо до класифікатора відповіді: інакше той міг
    би вирішити «не відповідати» і поставити 👍 замість запису правила.
    """
    if await handle_rule_command(msg):
        return
    if not await _panbot_reply(msg, chat):
        schedule_rules(context, msg)


async def remember_replied(msg: Message, chat: Chat) -> None:
    """Дописує в історію повідомлення, на яке відповіли, якщо бот його не отримав.

    Буває, що Telegram не доставляє боту повідомлення (31.12 — альбом,
    пересланий з каналу), але його текст приходить разом із реплаєм на нього.
    Без запису ланцюжок реплаїв обривався, і на «а це про що?» у відповідь на
    відповідь бота модель вже не бачила оригіналу."""
    reply = msg.reply_to_message
    if reply is None or reply.date is None:
        return
    ts = reply.date if reply.date.tzinfo else reply.date.replace(tzinfo=timezone.utc)
    if (datetime.now(timezone.utc) - ts).days >= config.DB_RETENTION_DAYS:
        return  # прибирання однаково його видалить
    record = replied_record(reply)
    if record is None:
        return
    user = reply.from_user
    try:
        added = await db_call(
            add_message, chat.id, reply.message_id,
            user.id if user else None, user.username if user else None,
            user.full_name if user else None,
            record, None, utc_ts(ts.astimezone(timezone.utc)),
        )
    except Exception as e:
        config.log.warning(f"Не вдалось дописати повідомлення {reply.message_id}, на яке відповіли: {e}")
        return
    if added:
        # Діагностика: які саме повідомлення до бота не доходять.
        config.log.info(
            f"Reply to unseen msg {reply.message_id} in chat {chat.id}: "
            f"kind={media_kind(reply) or 'text'}, text_len={len(message_body(reply))}, "
            f"forwarded={'yes' if reply.forward_origin else 'no'}, "
            f"media_group={'yes' if reply.media_group_id else 'no'}, "
            f"unknown={unknown_shapes(reply)}"
        )


def shape_of(value, depth: int = 0) -> str:
    """Структура значення без самих значень: ключі й типи, для діагностики.

    Напр. {text:str, media{type:str}} — щоб побачити, як влаштоване поле,
    якого бібліотека не знає, не пишучи в лог чужий вміст."""
    if depth >= 6:
        return "…"
    if isinstance(value, dict):
        inner = ", ".join(
            f"{k}{shape_of(v, depth + 1) if isinstance(v, (dict, list)) else ':' + type(v).__name__}"
            for k, v in list(value.items())[:40]
        )
        return "{" + inner + "}"
    if isinstance(value, list):
        if not value:
            return "[]"
        first = value[0]
        item = shape_of(first, depth + 1) if isinstance(first, (dict, list)) else type(first).__name__
        return f"[{len(value)}×{item}]"
    return type(value).__name__


def unknown_shapes(msg) -> str:
    """Поля, яких бібліотека не знає (новіший Bot API): назви, а для словників — структура."""
    extra = getattr(msg, "api_kwargs", None) or {}
    parts = []
    for key in sorted(extra):
        value = extra[key]
        parts.append(key + shape_of(value) if isinstance(value, (dict, list)) else key)
    return ",".join(parts) or "none"


PRIVATE_DIAG_FIELDS = (
    "text", "caption", "photo", "video", "animation", "document", "paid_media", "story",
    "poll", "sticker", "voice", "video_note", "audio",
)


async def log_private_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Діагностика: що саме Telegram віддає боту в особистих — без самого вмісту.

    Перешли боту в особисті пост, який він «не бачить» у чаті, і тут буде
    видно, з чим він приходить (відео, платне медіа, підпис, захист вмісту)."""
    msg = update.effective_message
    if msg is None:
        return
    origin = msg.forward_origin
    config.log.info(
        f"Private update {msg.message_id}: fields="
        f"{','.join(f for f in PRIVATE_DIAG_FIELDS if getattr(msg, f, None)) or 'none'}, "
        f"text_len={len(message_body(msg))}, "
        f"forwarded={getattr(origin, 'type', None) or 'no'}, "
        f"media_group={'yes' if msg.media_group_id else 'no'}, "
        f"protected={bool(msg.has_protected_content)}, spoiler={bool(msg.has_media_spoiler)}, "
        f"unknown={unknown_shapes(msg)}"
    )


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg: Message = update.effective_message
    chat: Chat = update.effective_chat

    # Бот працює в чаті, якщо той налаштований або на підсумки, або на PanBot
    if chat.id not in config.KNOWN_CHAT_IDS:
        return

    await db_call(ensure_chat_record, chat)
    await remember_replied(msg, chat)

    text = msg.text or msg.caption
    # Пост у форматі rich_message (без text і caption): пишемо в історію, щоб
    # підсумки й «зроби резюме цього» його бачили, але реакцій і відповідей
    # на сам пост не запускаємо — це пересланий матеріал, а не репліка.
    rich = rich_text(msg) if text is None else ""
    if text is None and not rich:
        return

    ts = msg.date
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)

    await db_call(
        add_message,
        chat.id,
        msg.message_id,
        (msg.from_user and msg.from_user.id) or None,
        (msg.from_user and msg.from_user.username) or None,
        (msg.from_user and msg.from_user.full_name) or None,
        str(text) if text is not None else f"[{RICH_KIND}] {rich}",
        (msg.reply_to_message and msg.reply_to_message.message_id) or None,
        utc_ts(ts.astimezone(timezone.utc)),
    )
    if text is None:
        config.log.info(f"Stored rich message {msg.message_id} in chat {chat.id}: {len(rich)} chars")
        return

    # Реакція-картинка на згадку теми (наприклад, Кличка) — у фоні.
    schedule_reaction(context, msg, text, chat.id)

    # «save» у відповідь на картинку обробляє окремий хендлер. Якщо картинку
    # надіслав сам бот, це ще й «відповідь боту» — без цієї перевірки бот
    # почав би на «save» балакати.
    if msg.reply_to_message and SAVE_PATTERN.match(str(text)):
        return

    if chat.id in config.PANBOT_CHAT_IDS:
        await _call_or_rules(context, msg, chat)


async def on_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Голосові й кружечки: розшифровка й токсична відповідь — у фоні."""
    msg: Message = update.effective_message
    chat: Chat = update.effective_chat

    if chat.id not in config.VOICE_CHAT_IDS:
        return

    await db_call(ensure_chat_record, chat)

    user_id = msg.from_user.id if msg.from_user else 0
    schedule_voice(context, msg, is_creator=user_id == CREATOR_USER_ID)


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Handler for any photo (image) message in chats where the bot is present.
    Now supports both photo and image document uploads!
    """
    msg = update.message or update.channel_post
    if not msg or not update.effective_chat:
        return

    chat = update.effective_chat

    config.log.info(f"Triggered on photo: chat {chat.id} msg {msg.message_id}")

    try:
        await db_call(ensure_chat_record, chat)
    except Exception as e:
        config.log.exception(f"ensure_chat_record failed: {e}")

    ts = msg.date or datetime.now(timezone.utc)

    if msg.photo:
        file_unique_id = msg.photo[-1].file_unique_id
    elif msg.document and msg.document.mime_type and msg.document.mime_type.startswith("image/"):
        file_unique_id = msg.document.file_unique_id
    else:
        config.log.warning(f"on_photo -- neither photo nor image document: message_id {msg.message_id}")
        return

    config.log.info(f"on_photo: file_unique_id={file_unique_id} in chat {chat.id}")

    ts_utc_int = utc_ts(ts)

    # First, store the photo message to ensure it's in the DB
    try:
        await db_call(
            upsert_photo_message,
            chat_id=chat.id,
            message_id=msg.message_id,
            ts_utc=ts_utc_int,
            file_unique_id=file_unique_id,
            user_id=msg.from_user.id if msg.from_user else None,
        )
        config.log.info(f"Photo/document stored: chat {chat.id} msg {msg.message_id}")
    except Exception as e:
        config.log.exception("upsert_photo_message failed: %s", e)

    # Підпис до фото — теж репліка в розмові. До on_message фото не доходять,
    # тож без цього підписи випадали з історії, підсумків і контексту бота.
    caption = getattr(msg, "caption", None)
    if caption:
        try:
            await db_call(
                add_message,
                chat.id,
                msg.message_id,
                msg.from_user.id if msg.from_user else None,
                msg.from_user.username if msg.from_user else None,
                msg.from_user.full_name if msg.from_user else None,
                f"[🖼 фото] {caption}",
                msg.reply_to_message.message_id if msg.reply_to_message else None,
                ts_utc_int,
            )
        except Exception as e:
            config.log.exception("Storing photo caption failed: %s", e)

    # Новини з каналів зазвичай пересилають фото з підписом, а такі
    # повідомлення до on_message не доходять — тож реакцію перевіряємо й тут.
    schedule_reaction(context, msg, getattr(msg, "caption", None), chat.id)

    # Баян (той самий чи перезбережений файл) перевіряє src/banka фоном.
    # «Ботяндра, що тут написано?» підписом до самої картинки.
    if chat.id in config.PANBOT_CHAT_IDS and caption:
        await _call_or_rules(context, msg, chat)


async def cmd_chatid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id

    provider_info = []
    if chat_id in config.OPENAI_CHAT_IDS:
        provider_info.append("OpenAI ✅")
    if chat_id in config.GEMINI_CHAT_IDS:
        provider_info.append("Gemini ✅")
    if chat_id in config.PANBOT_CHAT_IDS:
        provider_info.append("PanBot ✅")

    if not provider_info:
        provider_info = ["❌ Not configured"]

    await update.effective_message.reply_html(
        f"<code>{chat_id}</code>\nServices: <b>{', '.join(provider_info)}</b>"
    )


async def cmd_summary_now(update: Update, context: ContextTypes.DEFAULT_TYPE):
    now_local = datetime.now(tz=config.KYIV)
    start_local = datetime.combine(
        now_local.date(), dtime.min, tzinfo=config.KYIV
    )  # сьогодні від 00:00
    await _summary_command(
        update, context, "summary_now", start_local, now_local,
        empty_text="<b>#Підсумки_дня — сьогодні</b>\n\nПоки що немає даних або нічого не згрупувалося.",
    )


async def cmd_summary_last_day(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Підсумок дня з останнього щоденного поста — на цю команду веде підказка в ньому.

    /summary_now після півночі підсумовує вже новий день, тож для поста не підходить.
    """
    start_local, end_local = last_digest_bounds(datetime.now(tz=config.KYIV))
    await _summary_command(
        update, context, "summary_last_day", start_local, end_local,
        empty_text=(
            f"<b>#Підсумки_дня — {start_local:%d.%m.%Y}</b>\n\n"
            "За цей день немає даних або нічого не згрупувалося."
        ),
    )


async def _summary_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    command: str,
    start_local: datetime,
    end_local: datetime,
    empty_text: str,
):
    chat = update.effective_chat

    # Check if this chat is allowed (either Gemini or OpenAI)
    if chat.id not in config.ALLOWED_CHAT_IDS:
        await update.effective_message.reply_text(
            "❌ Цей чат не налаштовано для використання AI-підсумків.\n"
            "Зверніться до адміністратора бота."
        )
        return

    # Parse toxicity level from command arguments
    toxicity_level = 9  # Default to maximum toxicity

    if context.args:
        try:
            toxicity_level = int(context.args[0])
            if not (0 <= toxicity_level <= 9):
                await update.effective_message.reply_text(
                    "❌ Рівень токсичності має бути від 0 (дружелюбний) до 9 (максимально токсичний)."
                )
                return
        except ValueError:
            await update.effective_message.reply_text(
                f"❌ Невірний формат. Використовуйте: /{command} [0-9]\n"
                "0 = дружелюбний стиль, 9 = максимально токсичний стиль."
            )
            return

    # Choose appropriate placeholder based on toxicity level
    if toxicity_level <= 2:
        placeholder_messages = [
            "⏳ Хвилинку, аналізую ваші повідомлення...",
            "🤔 Зараз подивлюся, що цікавого було в чаті.",
            "📝 Готую підсумок дня для вас!",
        ]
    elif toxicity_level <= 5:
        placeholder_messages = [
            "⏳ Ну добре, зараз розберемося з вашими розмовами...",
            "🧐 Спробую знайти щось осмислене у вашому чаті.",
            "📊 Аналізую ваші словесні потоки...",
        ]
    else:
        placeholder_messages = INITIAL_PLACEHOLDERS

    # Send a placeholder message first to acknowledge the command
    placeholder_message = await update.effective_message.reply_html(
        random.choice(placeholder_messages)
    )

    # Perform the long-running summary generation
    text = await summarize_day(
        chat, start_local, end_local, context, toxicity_level, command=command
    )

    # Prepare the final text
    if not text:
        text = empty_text

    # Edit the placeholder message with the final summary
    await placeholder_message.edit_text(
        text, parse_mode=ParseMode.HTML, disable_web_page_preview=True
    )


async def cmd_enable_summaries(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat

    # Check if this chat is allowed (either Gemini or OpenAI)
    if chat.id not in config.ALLOWED_CHAT_IDS:
        await update.effective_message.reply_text(
            "❌ Цей чат не налаштовано для використання AI-підсумків.\n"
            "Зверніться до адміністратора бота."
        )
        return

    await db_call(ensure_chat_record, chat)
    await db_call(set_summaries_enabled, chat.id, True)
    await update.effective_message.reply_text(
        "✅ Daily summaries enabled for this chat."
    )


async def cmd_disable_summaries(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat

    # Check if this chat is allowed (either Gemini or OpenAI)
    if chat.id not in config.ALLOWED_CHAT_IDS:
        await update.effective_message.reply_text(
            "❌ Цей чат не налаштовано для використання AI-підсумків.\n"
            "Зверніться до адміністратора бота."
        )
        return

    await db_call(ensure_chat_record, chat)
    await db_call(set_summaries_enabled, chat.id, False)
    await update.effective_message.reply_text(
        "🚫 Daily summaries disabled for this chat."
    )


async def cmd_status_summaries(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat

    # Determine AI provider and configuration status
    if chat.id in config.OPENAI_CHAT_IDS:
        provider_status = "OpenAI ✅"
    elif chat.id in config.GEMINI_CHAT_IDS:
        provider_status = "Gemini ✅"
    else:
        provider_status = "❌ Not configured"

    # Check if summaries are enabled in database
    enabled = await db_call(is_summaries_enabled, chat.id)

    status_text = (
        f"**Configuration Status:**\n"
        f"AI Provider: {provider_status}\n"
        f"Daily Summaries: {'ENABLED ✅' if enabled else 'DISABLED 🚫'}"
    )

    await update.effective_message.reply_text(status_text)
