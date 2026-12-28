"""Картинки для банки: хеш, що переживає перезбереження, і порівняння через Decisions.

`file_unique_id` ловить лише той самий файл. Та сама картинка, перезбережена,
стиснута чи переслана з іншого каналу, — це вже інший файл. dHash (різниця
яскравості сусідніх пікселів зменшеної картинки) для неї майже не змінюється,
тож відбирає кандидатів, а остаточно порівнює Decisions за самими картинками.
"""
import base64
import io

from PIL import Image

import src.tools.config as config
from src.core import decisions

HASH_SIDE = 8
_MASK = (1 << 64) - 1

# Найменше фото Telegram (~90 px) — для хеша досить і завантажується миттю.
# Для порівняння моделлю беремо більше, але не оригінал: detail=low однаково
# зменшує до 512 px.
COMPARE_SIDE = 640

SAME_PICTURE_INSTRUCTIONS = (
    "Дві картинки з чату. Чи це та сама картинка — той самий мем, фото чи скрін, "
    "можливо, перезбережений, стиснутий, трохи обрізаний чи іншого розміру? "
    "Схожі за темою, але різні картинки — ні."
)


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


def _data_url(data: bytes) -> str:
    """JPEG до 512 px: картинка-документ буває PNG чи WebP, а detail=low більшого не бачить."""
    with Image.open(io.BytesIO(data)) as im:
        im = im.convert("RGB")
        im.thumbnail((512, 512))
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
