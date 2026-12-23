"""«Ботяндра, намалюй…» — картинка від gpt-image у відповідь.

Два кроки. Спершу текстова модель з контекстом розмови перетворює прохання
на опис для художника й підпис у стилі ботяндри: «намалюй Петра на його BMW»
без історії чату нічого не скаже генератору. Потім gpt-image малює — або
з нуля, або перемальовує фото, якщо прохання прийшло з фото чи у відповідь
на нього.

Ліміти окремі від звичайних відповідей: картинка коштує ~$0.055, тобто
в десятки разів дорожча за текст.
"""
import asyncio
import base64
import html
import re
from datetime import datetime

from langchain_core.messages import HumanMessage, SystemMessage
from openai import AsyncOpenAI, BadRequestError
from pydantic import BaseModel, Field
from telegram import Message
from telegram.constants import ChatAction, ParseMode

import src.tools.config as config
from src.agent.graph import format_context
from src.core.llm import get_structured_llm
from src.panbot.history.manager import ChatContextHistory
from src.panbot.vision import find_image
from src.tools.db import add_message, claim_image_slot, db_call, release_image_slot
from src.tools.utils import utc_ts

# Дієслово-прохання, а не будь-яка згадка: «я вчора малював» — не запит.
DRAW_PATTERN = re.compile(
    r"\b(?:на|пере|до)?малюй(?:те)?\b|\bнарисуй(?:те)?\b|\bзобрази(?:ть)?\b"
    r"|\bзгенеруй(?:те)?\s+(?:картинк|малюн|зображенн|фот|арт)",
    re.IGNORECASE,
)

# Контекст для малювання ширший, ніж для звичайної відповіді: на «намалюй,
# як ти бачиш наш чат» восьми останніх реплік мало — картинка й підпис
# чіплялись за останню хвилину розмови.
DRAW_CONTEXT_MESSAGES = 60
DRAW_CONTEXT_CHARS = 300
# Повідомлення, на яке відповідають (часто самарі чату), — майже повністю.
REPLIED_CHARS = 4000

# Telegram обрізає підпис до фото на 1024 символах.
CAPTION_LIMIT = 1024
# Ціна токена картинки на виході для оцінки в лозі (gpt-image-2.6, $/1M).
OUTPUT_USD_PER_M = 30.0
INPUT_USD_PER_M = 8.0

LIMIT_USER_TEXT = (
    "Ліміт — {n} картинки на людину на день, і свої ти вже намалював. "
    "Завтра пензлі знову твої 🎨"
)
LIMIT_CHAT_TEXT = (
    "На сьогодні фарби в чаті скінчились: {n} картинок на всіх. Завтра намалюю 🎨"
)
REFUSED_TEXT = "Таке я не малюватиму — навіть пензель червоніє 🙈 Спробуй щось інше."
FAILED_TEXT = "Пензель зламався, картинка не вийшла 🫠 Спробуй ще раз трохи згодом."

PLAN_SYSTEM = """Ти — ботяндра, дотепний український чат-бот, і тебе попросили намалювати картинку.
Твоє завдання — підготувати два тексти:
1. image_prompt — детальний опис картинки для генератора зображень (англійською).
   Що малювати, визначає ПРОХАННЯ. Контекст потрібен, щоб розкрити посилання в ньому:
   займенники, «це», «його машину», прізвиська, внутрішні жарти чату.
   - Якщо прохання про конкретне («намалюй це», «його BMW») — бери те, на що воно
     вказує: повідомлення, на яке відповідають, або останні репліки.
   - Якщо прохання про чат загалом («як ти бачиш наш чат», «групове фото учасників»,
     «за цим самарі») — збери теми, людей і жарти з УСЬОГО фону та з повідомлення,
     на яке відповідають. Не будуй картинку довкола останніх двох-трьох реплік.
   - Тем, яких немає ні в проханні, ні в контексті, не вигадуй.
   Додай стиль, композицію, настрій. Якщо стиль не задано — обери доречний сам.
   Якщо є вхідне фото — опиши, як саме його змінити, а не що на ньому вже є.
   Реальних людей з чату малюй як узагальнених персонажів за описом, без фото їхніх облич.
2. caption — короткий підпис до картинки українською (до 200 символів), у твоєму
   іронічному стилі. Підпис — про те, що намальовано і навіщо просили, а не відповідь
   на випадкові останні репліки чату, які до прохання не стосуються.
   Про себе — у чоловічому роді. Не переказуй image_prompt.
"""


class DrawPlan(BaseModel):
    image_prompt: str = Field(description="Детальний опис картинки англійською для генератора")
    caption: str = Field(description="Короткий іронічний підпис українською, до 200 символів")


_client: AsyncOpenAI | None = None


def _openai() -> AsyncOpenAI:
    global _client
    if _client is None:
        _client = AsyncOpenAI(api_key=config.OPENAI_API_KEY)
    return _client


def is_draw_request(text: str | None) -> bool:
    return bool(text and DRAW_PATTERN.search(text))


def _today() -> str:
    return datetime.now(tz=config.KYIV).date().isoformat()


async def _keep_uploading(message: Message, stop: asyncio.Event) -> None:
    """«надсилає фото…» у шапці чату, поки малюємо: генерація триває 10–40 с.

    Дія Telegram гасне за ~5 с, тож повторюємо її."""
    while not stop.is_set():
        try:
            await message.chat.send_action(ChatAction.UPLOAD_PHOTO)
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop.wait(), timeout=4.5)
        except asyncio.TimeoutError:
            pass


def _replied_text(message: Message) -> str:
    reply_to = message.reply_to_message
    if reply_to is None:
        return ""
    text = reply_to.text or reply_to.caption or ""
    if not text:
        return ""
    if len(text) > REPLIED_CHARS:
        text = text[:REPLIED_CHARS] + "…"
    author = getattr(getattr(reply_to, "from_user", None), "full_name", None) or "учасник"
    return f"{author}: {text}"


async def plan_drawing(message: Message, user_text: str, has_photo: bool) -> DrawPlan:
    # Фон чату беремо завжди, навіть для реплаю: інакше на «намалюй чат за
    # цим самарі» модель бачила б лише самарі без живої розмови.
    background = ChatContextHistory(
        chat_id=message.chat.id, current_message_id=message.message_id, reply_to_id=None
    )
    context = format_context(
        await db_call(lambda: background.messages),
        messages=DRAW_CONTEXT_MESSAGES,
        chars=DRAW_CONTEXT_CHARS,
    )
    replied = _replied_text(message)
    author = message.from_user.full_name if message.from_user else "учасник"
    parts = []
    if context:
        parts.append(f"ФОН ЧАТУ (останні повідомлення, від старих до нових):\n{context}")
    if replied:
        parts.append(f"ПОВІДОМЛЕННЯ, НА ЯКЕ ВІДПОВІДАЄ ПРОХАННЯ:\n{replied}")
    parts.append(f"ПРОХАННЯ від {author}:\n{user_text}")
    if has_photo:
        parts.append("До прохання додано фото — його треба перемалювати/змінити.")
    llm = get_structured_llm(DrawPlan, chat_id=message.chat.id, purpose="chat")
    return await llm.ainvoke(
        [SystemMessage(content=PLAN_SYSTEM), HumanMessage(content="\n\n".join(parts))]
    )


async def _photo_bytes(message: Message) -> bytes | None:
    found = find_image(message)
    if found is None:
        return None
    media, _mime, _from_reply = found
    file = await media.get_file()
    return bytes(await file.download_as_bytearray())


async def render(prompt: str, photo: bytes | None) -> tuple[bytes, object]:
    """PNG і usage від gpt-image. Фото — перемальовуємо, інакше малюємо з нуля."""
    common = dict(
        model=config.IMAGE_MODEL_NAME,
        prompt=prompt,
        quality=config.IMAGE_QUALITY,
        size=config.IMAGE_SIZE,
    )
    if photo is not None:
        result = await _openai().images.edit(image=("photo.jpg", photo, "image/jpeg"), **common)
    else:
        result = await _openai().images.generate(**common)
    return base64.b64decode(result.data[0].b64_json), getattr(result, "usage", None)


def _usage_usd(usage) -> str:
    if usage is None:
        return "?"
    out = getattr(usage, "output_tokens", 0) or 0
    inp = getattr(usage, "input_tokens", 0) or 0
    return f"${(out * OUTPUT_USD_PER_M + inp * INPUT_USD_PER_M) / 1e6:.3f} (in {inp}, out {out})"


def _is_moderation_block(e: BadRequestError) -> bool:
    code = getattr(e, "code", None) or ""
    text = str(e).lower()
    return code in ("moderation_blocked", "content_policy_violation") or "safety" in text


async def handle_draw(message: Message) -> None:
    """Малює на прохання. Усе — відповіддю в чат; винятків назовні не кидає."""
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    user_text = message.text or message.caption or ""
    today = _today()

    blocked = await db_call(
        claim_image_slot, user_id, chat_id, today,
        config.IMAGE_DAILY_LIMIT, config.IMAGE_CHAT_DAILY_LIMIT,
    )
    if blocked == "user":
        await message.reply_text(LIMIT_USER_TEXT.format(n=config.IMAGE_DAILY_LIMIT))
        return
    if blocked == "chat":
        await message.reply_text(LIMIT_CHAT_TEXT.format(n=config.IMAGE_CHAT_DAILY_LIMIT))
        return

    stop = asyncio.Event()
    uploading = asyncio.create_task(_keep_uploading(message, stop))
    try:
        photo = await _photo_bytes(message)
        plan = await plan_drawing(message, user_text, has_photo=photo is not None)
        image, usage = await render(plan.image_prompt, photo)
    except BadRequestError as e:
        await db_call(release_image_slot, user_id, chat_id, today)
        if _is_moderation_block(e):
            config.log.info(f"Draw: модерація відхилила запит у чаті {chat_id}")
            await message.reply_text(REFUSED_TEXT)
        else:
            config.log.warning(f"Draw: OpenAI відхилив запит у чаті {chat_id}: {e}")
            await message.reply_text(FAILED_TEXT)
        return
    except Exception as e:
        await db_call(release_image_slot, user_id, chat_id, today)
        config.log.exception(f"Draw: не вдалось намалювати в чаті {chat_id}: {e}")
        await message.reply_text(FAILED_TEXT)
        return
    finally:
        stop.set()
        await uploading

    caption = plan.caption.strip()
    sent = await message.reply_photo(
        photo=image,
        caption=html.escape(caption)[:CAPTION_LIMIT],
        parse_mode=ParseMode.HTML,
    )
    config.log.info(
        f"Draw: картинка в чаті {chat_id} ({'перемальовка' if photo else 'з нуля'}), "
        f"{_usage_usd(usage)}"
    )

    # В історію — що саме намальовано: інакше «перемалюй з котом» наступним
    # повідомленням не матиме контексту.
    try:
        await db_call(
            add_message, chat_id, sent.message_id, config.BOT_USER_ID, None, "PanBot",
            f"[намалював: {plan.image_prompt[:300]}] {caption}",
            message.message_id, utc_ts(sent.date),
        )
    except Exception as e:
        config.log.warning(f"Draw: не вдалось записати картинку в історію: {e}")
