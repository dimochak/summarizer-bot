"""Справжні обличчя в малюнках — лише тих, хто сам погодився (/face_on).

Згоду вмикає й знімає тільки сама людина: бот бере user_id відправника
команди, тож увімкнути її за іншого неможливо. Самих фото бот не зберігає:
у базі лише прапорець і, якщо людина вказала своє фото з чату, його file_id.
Аватарку бот бере з Telegram на момент малювання й одразу забуває.

Кого малювати, визначають лише явні ознаки: автор прохання, автор
повідомлення, на яке відповідають, і згадки (@username чи вибрані зі
списку). Вгадувати людей за іменами в тексті не беремось: у чаті три Саші.
"""
import asyncio
from dataclasses import dataclass

from telegram import Message, MessageEntity, Update
from telegram.ext import ContextTypes

import src.tools.config as config
from src.tools.db import (
    db_call,
    find_user_by_username,
    get_face_consents,
    revoke_face_consent,
    set_face_consent,
)

# Скільки картинок модель отримує на вході разом із фото для перемальовки:
# 4 обличчя в тесті тримались впізнавано, далі риси «пливуть».
MAX_INPUT_IMAGES = 4
# Більше кандидатів не шукаємо: решта однаково не влізе.
MAX_CANDIDATES = 6
FACE_FETCH_TIMEOUT = 15

ON_TEXT = (
    "Ок, тепер можу малювати тебе з {source}. На час малювання фото йде в OpenAI, "
    "у мене воно не зберігається. Вимкнути — /face_off."
)
ON_PHOTO_SOURCE = "цього фото"
ON_AVATAR_SOURCE = "аватарки (якщо вона не прихована налаштуваннями приватності)"
ON_FOREIGN_PHOTO_TEXT = "Обличчя можна дати лише своє: відповідай /face_on на власне фото."
OFF_TEXT = "Готово, більше не малюю тебе з обличчям. Буду малювати, як уявляю."
OFF_NOTHING_TEXT = "Та я й так тебе з обличчям не малював."
STATUS_ON_TEXT = "Обличчя увімкнене: малюю тебе з {source}. Вимкнути — /face_off."
STATUS_OFF_TEXT = "Обличчя вимкнене: малюю тебе узагальнено. Увімкнути — /face_on."
NOT_HERE_TEXT = "Тут я не малюю, тож і обличчя тут ні до чого."


@dataclass
class Person:
    """Людина, яку можуть попросити намалювати."""

    user_id: int
    name: str
    role: str  # «автор прохання», «автор повідомлення», «згаданий»
    consent: bool = False
    face: bytes | None = None


# --- команди ---

def _allowed(chat) -> bool:
    return chat.type == "private" or chat.id in config.IMAGE_CHAT_IDS


def _own_photo_file_id(message: Message) -> tuple[str | None, bool]:
    """(file_id найбільшого розміру, чи фото чуже) з реплаю на фото."""
    reply = message.reply_to_message
    if reply is None or not reply.photo:
        return None, False
    owner = reply.from_user.id if reply.from_user else None
    if owner != message.from_user.id:
        return None, True
    return reply.photo[-1].file_id, False


async def cmd_face_on(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if message is None or message.from_user is None:
        return
    if not _allowed(message.chat):
        await message.reply_text(NOT_HERE_TEXT)
        return
    file_id, foreign = _own_photo_file_id(message)
    if foreign:
        await message.reply_text(ON_FOREIGN_PHOTO_TEXT)
        return
    await db_call(set_face_consent, message.from_user.id, file_id)
    config.log.info(f"Face: згода увімкнена ({'фото' if file_id else 'аватарка'})")
    source = ON_PHOTO_SOURCE if file_id else ON_AVATAR_SOURCE
    await message.reply_text(ON_TEXT.format(source=source))


async def cmd_face_off(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if message is None or message.from_user is None:
        return
    removed = await db_call(revoke_face_consent, message.from_user.id)
    if removed:
        config.log.info("Face: згода знята")
    await message.reply_text(OFF_TEXT if removed else OFF_NOTHING_TEXT)


async def cmd_face_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if message is None or message.from_user is None:
        return
    uid = message.from_user.id
    consents = await db_call(get_face_consents, [uid])
    if uid not in consents:
        await message.reply_text(STATUS_OFF_TEXT)
        return
    source = "свого фото з чату" if consents[uid] else "аватарки"
    await message.reply_text(STATUS_ON_TEXT.format(source=source))


# --- хто на картинці ---

def _entities(message: Message) -> dict:
    """Сутності тексту чи підпису як {entity: текст}."""
    types = [MessageEntity.MENTION, MessageEntity.TEXT_MENTION]
    try:
        if message.text:
            return message.parse_entities(types)
        if message.caption:
            return message.parse_caption_entities(types)
    except Exception:
        pass
    return {}


async def find_candidates(message: Message) -> list[Person]:
    """Люди, на яких явно вказує прохання. Порядок — як їх варто нумерувати."""
    people: list[Person] = []
    seen: set[int] = {config.BOT_USER_ID}

    def add(user_id: int | None, name: str, role: str):
        if user_id and user_id not in seen and len(people) < MAX_CANDIDATES:
            seen.add(user_id)
            people.append(Person(user_id=user_id, name=name, role=role))

    author = message.from_user
    if author:
        add(author.id, author.full_name, "автор прохання")

    reply = message.reply_to_message
    if reply is not None and reply.from_user and not reply.from_user.is_bot:
        add(reply.from_user.id, reply.from_user.full_name, "автор повідомлення, на яке відповідають")

    for entity, text in _entities(message).items():
        if entity.type == MessageEntity.TEXT_MENTION and entity.user:
            add(entity.user.id, entity.user.full_name, "згаданий у проханні")
        elif entity.type == MessageEntity.MENTION:
            row = await db_call(find_user_by_username, message.chat.id, text.lstrip("@"))
            if row:
                add(row["user_id"], row["full_name"] or text, f"згаданий у проханні ({text})")
    return people


async def _download_face(bot, user_id: int, file_id: str | None) -> bytes | None:
    """Фото обличчя: вказане людиною або поточна аватарка. None — недоступне."""
    if file_id is None:
        photos = await bot.get_user_profile_photos(user_id, limit=1)
        if not photos.total_count or not photos.photos:
            return None  # аватарки немає або вона прихована від бота
        file_id = photos.photos[0][-1].file_id
    file = await bot.get_file(file_id)
    return bytes(await file.download_as_bytearray())


async def resolve_people(message: Message) -> list[Person]:
    """Кандидати з позначкою згоди й, де можна, фото обличчя.

    Хто з них справді на картинці, вирішує планувальник; скільки облич
    влізе — обрізає handle_draw."""
    people = await find_candidates(message)
    if not people:
        return []
    consents = await db_call(get_face_consents, [p.user_id for p in people])
    bot = message.get_bot()

    async def fetch(person: Person):
        person.consent = person.user_id in consents
        if not person.consent:
            return
        try:
            person.face = await asyncio.wait_for(
                _download_face(bot, person.user_id, consents[person.user_id]),
                timeout=FACE_FETCH_TIMEOUT,
            )
        except Exception as e:
            config.log.warning(f"Face: не вдалось отримати фото: {e!r}")

    await asyncio.gather(*(fetch(p) for p in people))
    return people
