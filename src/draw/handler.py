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
from src.core import decisions
from src.agent.graph import format_context
from src.core.llm import get_structured_llm
from src.draw.faces import MAX_INPUT_IMAGES, Person, resolve_people
from src.panbot.history.manager import ChatContextHistory
from src.panbot.vision import find_image
from src.tools.db import (
    add_message,
    claim_image_slot,
    db_call,
    get_bot_drawing,
    release_image_slot,
)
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
    "На сьогодні фарби в чаті скінчились — ліміт на всіх: {n} на день. Завтра намалюю 🎨"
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
   Якщо просять змінити фото чи ТВІЙ ПОПЕРЕДНІЙ МАЛЮНОК («прибери фон», «зроби вечір»,
   «а тепер з котом») — image_prompt має зберегти все, крім того, що просять змінити:
   ту саму сцену, людей, стиль і композицію. Почни з «Edit the input image:».
   Якщо ж просять перемалювати фото в іншому стилі — тоді змінюй стиль.
   ЛЮДИ. Тобі дають список учасників, на яких вказує прохання, з мітками F1, F2…
   - «є фото обличчя»: якщо людина справді має бути на картинці, називай її в image_prompt
     лише міткою (F1, F2) — генератор отримає її обличчя окремо — і додай мітку в faces.
     Малюй їх впізнавано й доброзичливо: дружня карикатура — так; приниження, потворність,
     сексуалізація, насильство над ними — ні, навіть якщо про це просять.
   - без фото обличчя: малюй узагальненим персонажем за описом з контексту, без рис
     реальної людини, і в faces не додавай.
   - Автор прохання в списку завжди, але малюй його, лише коли просять («намалюй мене»,
     «нас», «як я…»).
   Решту реальних людей з чату — лише узагальненими персонажами.
2. caption — короткий підпис до картинки українською (до 200 символів), у твоєму
   іронічному стилі. Підпис — про те, що намальовано і навіщо просили, а не відповідь
   на випадкові останні репліки чату, які до прохання не стосуються.
   Якщо людину просили намалювати, а обличчя вона не дала (/face_on) чи аватарка
   прихована, — можна іронічно про це згадати. Тегів @ у підписі не став.
   Про себе — у чоловічому роді. Не переказуй image_prompt.
3. faces — мітки людей з фото обличчя, які справді є на картинці (не більше {max_faces}).
"""


EDIT_INSTRUCTIONS = """Людина звертається до чат-бота з картинкою: надіслала її з підписом,
відповіла на чиєсь фото або на картинку, яку намалював сам бот.
Твердження: людина просить ЗМІНИТИ саму картинку — щось додати, прибрати, замінити, виправити,
змінити стиль, настрій, колір, ракурс, перемалювати чи зробити ще варіант. Прохання може бути
неявним, без дієслова «намалюй»: «прибери людей з фону», «зроби чорно-білим», «а тепер з котом»,
«а вночі?», «те саме, але в аніме», «ще раз», «додай йому корону».
Твердження хибне, якщо це питання про картинку, прохання описати, прочитати текст, оцінити,
пояснити мем, коментар, сміх чи подяка («що тут написано?», «хто це?», «оціни», «ахаха топ»,
«дякую», «чого в нього три руки?»)."""


# Слова, з якими прохання намалювати можливе, але регулярка певних наказових
# форм його не ловить: «можеш намалювати…», «намалюєш?», «зроби картинку…».
# Лише з ними питаємо Decisions — на решту повідомлень жодного зайвого виклику.
DRAW_HINT = re.compile(r"малю|рису|картин|зображ|генеру|ілюстрац|аватар|постер|лого", re.IGNORECASE)

DRAW_ASK_INSTRUCTIONS = """Людина пише чат-боту, який уміє генерувати картинки.
Твердження: людина просить бота ЗАРАЗ створити нову картинку — у будь-якій формі: «можеш намалювати
кота?», «намалюєш мені…», «хочу малюнок з…», «зроби картинку, де…», «а згенеруєш аватарку?»,
«було б круто побачити це на картинці», «нарисувати сможеш?».
Твердження хибне, якщо людина лише говорить про малювання чи картинки, розповідає про себе
(«я малював у дитинстві», «мій малюнок»), питає про вміння без прохання щось створити
(«ти вмієш малювати?», «як ти малюєш?»), просить описати, оцінити чи знайти картинку,
або питає про картину як витвір мистецтва («хто намалював Мону Лізу?»)."""


class DrawPlan(BaseModel):
    image_prompt: str = Field(description="Детальний опис картинки англійською для генератора")
    caption: str = Field(description="Короткий іронічний підпис українською, до 200 символів")
    faces: list[str] = Field(
        default_factory=list,
        description="Мітки (F1, F2…) людей з фото обличчя, які є на картинці",
    )


_client: AsyncOpenAI | None = None


def _openai() -> AsyncOpenAI:
    global _client
    if _client is None:
        _client = AsyncOpenAI(api_key=config.OPENAI_API_KEY)
    return _client


def is_draw_request(text: str | None) -> bool:
    return bool(text and DRAW_PATTERN.search(text))


async def is_draw_ask(text: str | None) -> bool:
    """Чи просить людина намалювати — коли наказової форми немає.

    «Можеш намалювати…» регулярка не бачила, і модель відповіді малювала
    собаку з емодзі. Decisions питаємо, лише якщо в тексті є слово про
    картинку; збій — «ні», тоді бот відповість текстом."""
    if not text or not DRAW_HINT.search(text):
        return False
    try:
        answer, = await decisions.decide(
            decisions.text_input(f"ЩО КАЖЕ ЛЮДИНА: {text}"),
            [decisions.predicate("draw", DRAW_ASK_INSTRUCTIONS)],
        )
    except Exception as e:
        config.log.warning(f"Draw: не вдалось визначити, чи це прохання намалювати: {e!r}")
        return False
    p = decisions.probability_of(answer)
    config.log.info(f"Draw: p(намалюй)={p:.2f}")
    return p >= config.DRAW_MIN_PROBABILITY


async def previous_drawing(message: Message) -> str | None:
    """Якщо людина відповідає на малюнок бота — його запис з історії, інакше None."""
    reply = message.reply_to_message
    if reply is None or not reply.photo or reply.from_user is None:
        return None
    if reply.from_user.id != config.BOT_USER_ID:
        return None
    try:
        return await db_call(get_bot_drawing, message.chat.id, reply.message_id)
    except Exception as e:
        config.log.warning(f"Draw: не вдалось знайти попередній малюнок: {e!r}")
        return None


def has_image(message: Message) -> bool:
    """Чи є в повідомленні чи в реплаї картинка, яку можна перемалювати."""
    return find_image(message) is not None


async def is_edit_request(message: Message, previous: str | None = None) -> bool:
    """Чи просить людина змінити картинку — без слова «намалюй».

    Питаємо Decisions API лише, коли бота кличуть з картинкою: регулярка
    «прибери фон» від «що тут написано?» не відрізнить. Будь-який збій —
    «ні», тоді бот просто відповість текстом.
    previous — запис про малюнок бота, якщо відповідають на нього."""
    text = message.text or message.caption or ""
    if not text.strip():
        return False
    what = f"малюнок бота: {previous[:500]}" if previous else "фото з чату"
    try:
        answer, = await decisions.decide(
            decisions.text_input(f"КАРТИНКА: {what}\n\nЩО КАЖЕ ЛЮДИНА: {text}"),
            [decisions.predicate("edit", EDIT_INSTRUCTIONS)],
        )
    except Exception as e:
        config.log.warning(f"Draw: не вдалось визначити, чи це правка картинки: {e!r}")
        return False
    p = decisions.probability_of(answer)
    config.log.info(f"Draw: p(правка)={p:.2f}")
    return p >= config.EDIT_MIN_PROBABILITY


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


def _people_block(people: list[Person]) -> str:
    lines = []
    for i, p in enumerate(people, 1):
        if p.face:
            state = "є фото обличчя"
        elif p.consent:
            state = "дозволив обличчя, але аватарка прихована — малюй узагальнено"
        else:
            state = "обличчя не дозволяв (/face_on) — малюй узагальнено"
        lines.append(f"- F{i}: {p.name} ({p.role}) — {state}")
    return "\n".join(lines)


async def plan_drawing(
    message: Message,
    user_text: str,
    has_photo: bool,
    people: list[Person] = (),
    previous: str | None = None,
) -> DrawPlan:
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
    if people:
        parts.append(f"ЛЮДИ, НА ЯКИХ ВКАЗУЄ ПРОХАННЯ:\n{_people_block(people)}")
    parts.append(f"ПРОХАННЯ від {author}:\n{user_text}")
    if previous and has_photo:
        parts.append(
            "ЦЕ ТВІЙ ПОПЕРЕДНІЙ МАЛЮНОК (додано як фото), його треба змінити. "
            f"Що на ньому було:\n{previous}"
        )
    elif has_photo:
        parts.append("До прохання додано фото — його треба перемалювати/змінити.")
    max_faces = MAX_INPUT_IMAGES - (1 if has_photo else 0)
    llm = get_structured_llm(DrawPlan, chat_id=message.chat.id, purpose="chat")
    return await llm.ainvoke([
        SystemMessage(content=PLAN_SYSTEM.replace("{max_faces}", str(max_faces))),
        HumanMessage(content="\n\n".join(parts)),
    ])


def pick_faces(plan: DrawPlan, people: list[Person], has_photo: bool) -> list[tuple[str, Person]]:
    """[(мітка, людина)] — обличчя, які справді йдуть генератору, у порядку плану.

    Лише ті, хто має фото обличчя: мітку людини без згоди планувальник міг
    назвати помилково — її обличчя однаково не передаємо."""
    slots = MAX_INPUT_IMAGES - (1 if has_photo else 0)
    picked, seen = [], set()
    for label in plan.faces:
        label = label.strip().upper()
        if not label.startswith("F") or not label[1:].isdigit() or label in seen:
            continue
        idx = int(label[1:]) - 1
        if 0 <= idx < len(people) and people[idx].face:
            seen.add(label)
            picked.append((label, people[idx]))
    return picked[:slots]


def faces_prompt(prompt: str, faces: list[tuple[str, Person]], has_photo: bool) -> str:
    """Пояснення генератору, яке вхідне зображення — чиє обличчя."""
    if not faces:
        return prompt
    first = 2 if has_photo else 1
    lines = []
    if has_photo:
        lines.append("Input image 1 is the photo to transform.")
    for n, (label, _person) in enumerate(faces, first):
        lines.append(
            f"{label} is the person in input image {n}: keep their real facial features, "
            "hairstyle and accessories so they are clearly recognizable."
        )
    return prompt + "\n\n" + "\n".join(lines)


async def _photo_bytes(message: Message) -> bytes | None:
    found = find_image(message)
    if found is None:
        return None
    media, _mime, _from_reply = found
    file = await media.get_file()
    return bytes(await file.download_as_bytearray())


async def render(
    prompt: str, photo: bytes | None, faces: list[bytes] = ()
) -> tuple[bytes, object]:
    """PNG і usage від gpt-image. Є фото чи обличчя — малюємо з них, інакше з нуля."""
    common = dict(
        model=config.IMAGE_MODEL_NAME,
        prompt=prompt,
        quality=config.IMAGE_QUALITY,
        size=config.IMAGE_SIZE,
    )
    images = [("photo.jpg", photo, "image/jpeg")] if photo is not None else []
    images += [(f"face{i}.jpg", face, "image/jpeg") for i, face in enumerate(faces, 1)]
    if len(images) == 1:
        result = await _openai().images.edit(image=images[0], **common)
    elif images:
        result = await _openai().images.edit(image=images, **common)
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


async def handle_draw(message: Message, previous: str | None = None) -> None:
    """Малює на прохання. Усе — відповіддю в чат; винятків назовні не кидає.

    previous — запис про малюнок бота, на який відповідають: тоді це правка."""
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
        try:
            people = await resolve_people(message)
        except Exception as e:
            # Без облич — не привід не малювати.
            config.log.warning(f"Draw: не вдалось визначити людей: {e!r}")
            people = []
        has_photo = photo is not None
        plan = await plan_drawing(message, user_text, has_photo, people, previous)
        faces = pick_faces(plan, people, has_photo)
        prompt = faces_prompt(plan.image_prompt, faces, has_photo)
        image, usage = await render(prompt, photo, [p.face for _, p in faces])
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
    kind = "правка свого малюнка" if previous and photo else "перемальовка" if photo else "з нуля"
    config.log.info(
        f"Draw: картинка в чаті {chat_id} ({kind}, облич: {len(faces)}), {_usage_usd(usage)}"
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
