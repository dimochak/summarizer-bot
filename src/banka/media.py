"""Картинки для банки: хеш, що переживає перезбереження, і порівняння через Decisions.

`file_unique_id` ловить лише той самий файл. Та сама картинка, перезбережена,
стиснута чи переслана з іншого каналу, — це вже інший файл. dHash (різниця
яскравості сусідніх пікселів зменшеної картинки) для неї майже не змінюється,
тож відбирає кандидатів, а остаточно порівнює Decisions за самими картинками.
"""
import base64
import io

from langchain_core.messages import HumanMessage
from PIL import Image
from pydantic import BaseModel, Field

import src.tools.config as config
from src.core import decisions
from src.core.llm import get_structured_llm

HASH_SIDE = 8
_MASK = (1 << 64) - 1

# Найменше фото Telegram (~90 px) — для хеша досить і завантажується миттю.
# Для порівняння моделлю беремо більше, але не оригінал: detail=low однаково
# зменшує до 512 px.
COMPARE_SIDE = 640
# Текст скріна з телефона на 640 px ще читається, але дрібний шрифт
# новинних сайтів — уже ні. 1280 — найбільший розмір фото в Telegram.
READ_SIDE = 1280

SAME_PICTURE_INSTRUCTIONS = (
    "Дві картинки з чату. Чи це та сама картинка — той самий мем, фото чи скрін, "
    "можливо, перезбережений, стиснутий, трохи обрізаний чи іншого розміру? "
    "Схожі за темою, але різні картинки — ні."
)


SCREENSHOT_INSTRUCTIONS = (
    "Картинка з групового чату. Якщо це скрін допису чи новини — з X, Threads, Telegram, Facebook, "
    "Instagram, сайту медіа чи статті, — перепиши основний текст допису дослівно, мовою оригіналу. "
    "Без імені автора, дати, лічильників, кнопок, реклами й іншого інтерфейсу. "
    "Якщо це мем, звичайне фото, листування, скрін застосунку чи гри або тексту на картинці майже немає — "
    "is_post=false і порожній text."
)


class Screenshot(BaseModel):
    is_post: bool = Field(description="Чи це скрін допису, новини чи статті")
    text: str = Field(description="Дослівний текст допису або порожній рядок")


def dhash(data: bytes) -> int:
    """64-бітний хеш зі знаком: так він вміщується в BIGINT Postgres."""
    with Image.open(io.BytesIO(data)) as im:
        gray = im.convert("L").resize((HASH_SIDE + 1, HASH_SIDE), Image.Resampling.LANCZOS)
        px = gray.tobytes()
    bits = 0
    for row in range(HASH_SIDE):
        for col in range(HASH_SIDE):
            i = row * (HASH_SIDE + 1) + col
            bits = (bits << 1) | (px[i] > px[i + 1])
    return bits - (1 << 64) if bits >= 1 << 63 else bits


def distance(a: int, b: int) -> int:
    """Кількість різних бітів (0 — однакові, 64 — протилежні)."""
    return ((a ^ b) & _MASK).bit_count()


def photo_sizes(message):
    """(розмір для хеша, розмір для порівняння) — PhotoSize або документ-картинка."""
    photo = getattr(message, "photo", None)
    if photo:
        smallest = min(photo, key=lambda s: s.width * s.height)
        fitting = [s for s in photo if max(s.width, s.height) <= COMPARE_SIDE]
        compare = max(fitting, key=lambda s: s.width * s.height) if fitting else smallest
        return smallest, compare
    document = getattr(message, "document", None)
    mime = getattr(document, "mime_type", None) or ""
    if document and mime.startswith("image/"):
        thumb = getattr(document, "thumbnail", None)
        return (thumb or document), document
    return None


def read_size(message):
    """Найбільше фото до READ_SIDE — для читання тексту на скріні."""
    photo = getattr(message, "photo", None)
    if photo:
        fitting = [s for s in photo if max(s.width, s.height) <= READ_SIDE]
        if fitting:
            return max(fitting, key=lambda s: s.width * s.height)
        return min(photo, key=lambda s: s.width * s.height)
    sizes = photo_sizes(message)
    return sizes[1] if sizes else None


def thumbnail_of(message):
    """Прев'ю відео чи гіфки: та сама відеоновина з різних каналів має те саме прев'ю."""
    for attr in ("video", "animation"):
        media = getattr(message, attr, None)
        thumb = getattr(media, "thumbnail", None) if media else None
        if thumb:
            return thumb
    return None


async def download(bot, file_id: str) -> bytes:
    file = await bot.get_file(file_id)
    return bytes(await file.download_as_bytearray())


def _data_url(data: bytes, side: int = 512) -> str:
    """JPEG до `side` px: картинка-документ буває PNG чи WebP, а detail=low більшого за 512 не бачить."""
    with Image.open(io.BytesIO(data)) as im:
        im = im.convert("RGB")
        im.thumbnail((side, side))
        out = io.BytesIO()
        im.save(out, "JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()


async def same_picture_probability(first: bytes, second: bytes) -> float:
    answer, = await decisions.decide(
        [{"role": "user", "content": [
            {"type": "input_text", "text": "Перша картинка:"},
            {"type": "input_image", "image_url": _data_url(first), "detail": "low"},
            {"type": "input_text", "text": "Друга картинка:"},
            {"type": "input_image", "image_url": _data_url(second), "detail": "low"},
        ]}],
        [decisions.predicate("same", SAME_PICTURE_INSTRUCTIONS)],
    )
    return decisions.probability_of(answer)


def is_same(probability: float) -> bool:
    return probability >= config.BANKA_IMAGE_SAME_MIN_PROBABILITY


async def screenshot_text(data: bytes, chat_id: int | None = None) -> str:
    """Текст допису зі скріна новини або "" для мему, фото й решти.

    Дешева модель правил, а не основна: читати текст зі скріна — не та задача,
    за яку варто платити $10 за 1M вихідних токенів."""
    llm = get_structured_llm(Screenshot, chat_id=chat_id, purpose="rules")
    result = await llm.ainvoke([HumanMessage(content=[
        {"type": "text", "text": SCREENSHOT_INSTRUCTIONS},
        {"type": "image_url", "image_url": {"url": _data_url(data, READ_SIDE)}},
    ])])
    return result.text.strip() if result.is_post else ""
