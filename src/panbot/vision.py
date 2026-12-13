"""Картинка, на яку дивиться ботяндра.

За місяць ~10 викликів були саме про картинки («що тут написано», «яка цифра
на малюнку», «це банка чи ні?»), а бот їх не бачив і просив «скинути фото».

Картинку беремо з самого повідомлення-виклику (фото з підписом «ботяндра, …»,
картинка документом) або з повідомлення, на яке відповідають. Відео, гіфки
й стікери свідомо поза межами: для них потрібні інші підходи, а запитів на
них не було.
"""
import base64
from dataclasses import dataclass

import src.tools.config as config

# Формати, які приймають і OpenAI, і Gemini. HEIC, SVG тощо пропускаємо:
# модель їх не прочитає, а помилка зіпсувала б усю відповідь.
SUPPORTED_MIME = {"image/jpeg", "image/png", "image/webp", "image/gif"}

# Запобіжник для картинок-документів: фото Telegram і так стискає.
MAX_BYTES = 10 * 1024 * 1024

# Найбільша сторона, якої досить, щоб прочитати текст на скріні.
# Більші розміри лише додають токенів: моделі все одно їх зменшують.
TARGET_SIDE = 1600


@dataclass(frozen=True)
class Image:
    data_url: str
    from_reply: bool  # картинка з повідомлення, на яке відповідають


def _pick_photo_size(sizes):
    """Найбільший варіант фото, що не перевищує TARGET_SIDE.

    Telegram дає кілька розмірів того самого фото; найбільший буває 2560px.
    """
    fitting = [s for s in sizes if max(s.width, s.height) <= TARGET_SIDE]
    if fitting:
        return max(fitting, key=lambda s: s.width * s.height)
    return min(sizes, key=lambda s: s.width * s.height)


def _media_of(message):
    """(файловий обʼєкт, mime) картинки в повідомленні або None."""
    if message is None:
        return None
    photo = getattr(message, "photo", None)
    if photo:
        return _pick_photo_size(photo), "image/jpeg"
    document = getattr(message, "document", None)
    mime = getattr(document, "mime_type", None) if document else None
    if mime in SUPPORTED_MIME:
        return document, mime
    return None


def find_image(message):
    """(файловий обʼєкт, mime, from_reply) — що саме показати моделі.

    Власна картинка повідомлення важливіша: якщо людина надіслала фото з
    підписом і водночас відповідає на інше фото, питає вона про своє.
    """
    own = _media_of(message)
    if own:
        return (*own, False)
    reply = _media_of(getattr(message, "reply_to_message", None))
    if reply:
        return (*reply, True)
    return None


async def fetch_image(message) -> Image | None:
    """Завантажує картинку для виклику. Будь-який збій — просто без картинки."""
    found = find_image(message)
    if found is None:
        return None
    media, mime, from_reply = found

    size = getattr(media, "file_size", None) or 0
    if size > MAX_BYTES:
        config.log.info(f"Vision: картинка {size} байт — завелика, пропускаю")
        return None

    try:
        file = await media.get_file()
        data = bytes(await file.download_as_bytearray())
    except Exception as e:
        config.log.warning(f"Vision: не вдалось завантажити картинку: {e}")
        return None

    if len(data) > MAX_BYTES:
        return None

    encoded = base64.b64encode(data).decode("ascii")
    return Image(data_url=f"data:{mime};base64,{encoded}", from_reply=from_reply)


def image_part(image: Image) -> dict:
    """Блок картинки для мультимодального повідомлення LangChain.

    Формат image_url з data-URL розуміють і ChatOpenAI (обидва API), і
    ChatGoogleGenerativeAI.
    """
    return {"type": "image_url", "image_url": {"url": image.data_url}}


def with_image(text: str, image: Image | None):
    """Вміст HumanMessage: рядок без картинки або список «текст + картинка»."""
    if image is None:
        return text
    return [{"type": "text", "text": text}, image_part(image)]
