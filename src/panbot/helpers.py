import tiktoken
import re
from src.tools.db import is_bot_message, get_user_traits
import src.tools.config as config

try:
    _encoder = tiktoken.encoding_for_model(config.OPENAI_MODEL_NAME)
except KeyError:
    _encoder = tiktoken.get_encoding("cl100k_base")

# Тип медіа в повідомленні — у порядку перевірки. Підпис до медіа лежить
# у caption, а не в text: раніше бот читав лише text і не бачив підписів
# пересланих відео (31.12: резюме поста з каналу Vae Victis).
MEDIA_KINDS = (
    ("paid_media", "платне медіа"),
    ("photo", "фото"),
    ("video", "відео"),
    ("animation", "гіфка"),
    ("video_note", "кружечок"),
    ("voice", "голосове"),
    ("audio", "аудіо"),
    ("sticker", "стікер"),
    ("poll", "опитування"),
    ("story", "сторіз"),
    ("document", "файл"),
)
# Довгий пост з каналу переказати просять найчастіше — даємо його майже цілком.
REPLIED_CHARS = 4000


RICH_KIND = "довгий пост"


def rich_text(message) -> str:
    """Текст поста у форматі rich_message — з'єднані текстові блоки.

    Такі пости (31.12 — пересланий з каналу Vae Victis) приходять без text і
    caption: вміст лежить у rich_message.blocks[].text, а цього поля не знає
    жодна версія python-telegram-bot, тож воно опиняється в api_kwargs.
    Блоки без тексту (картинки тощо) пропускаємо."""
    rich = (getattr(message, "api_kwargs", None) or {}).get("rich_message")
    blocks = rich.get("blocks") if isinstance(rich, dict) else None
    if not isinstance(blocks, list):
        return ""
    parts = (block.get("text") for block in blocks if isinstance(block, dict))
    return "\n".join(part.strip() for part in parts if isinstance(part, str) and part.strip())


def media_kind(message) -> str | None:
    for attr, label in MEDIA_KINDS:
        if getattr(message, attr, None):
            return label
    if "rich_message" in (getattr(message, "api_kwargs", None) or {}):
        return RICH_KIND
    return None


def message_body(message) -> str:
    """Текст повідомлення: text, у медіа — підпис (caption), у rich_message — блоки."""
    return (
        getattr(message, "text", None) or getattr(message, "caption", None) or rich_text(message)
    ).strip()


def author_of(message) -> str:
    user = getattr(message, "from_user", None)
    name = getattr(user, "full_name", None)
    if name and getattr(user, "id", None) not in (1087968824, 777000):
        return name
    sender_chat = getattr(message, "sender_chat", None)
    return getattr(sender_chat, "title", None) or name or "учасник"


def forwarded_from(message) -> str | None:
    origin = getattr(message, "forward_origin", None)
    if origin is None:
        return None
    chat = getattr(origin, "chat", None) or getattr(origin, "sender_chat", None)
    user = getattr(origin, "sender_user", None)
    return (
        getattr(chat, "title", None)
        or getattr(user, "full_name", None)
        or getattr(origin, "sender_user_name", None)
        or "інше джерело"
    )


def get_quoted_block(message) -> str:
    """Повідомлення, на яке відповідають, — для промпту.

    Його текст приходить разом із реплаєм, навіть коли самого повідомлення
    бот не отримав і в базі його немає. Без тексту (відео без підпису, вміст,
    який Telegram ботам не віддає) — явна позначка: інакше модель на «зроби
    резюме цього» переказувала останній пост із фону чату."""
    reply = getattr(message, "reply_to_message", None)
    if reply is None:
        return ""
    try:
        body = message_body(reply)
        kind = media_kind(reply)
        source = forwarded_from(reply)
        who = author_of(reply)
        if source:
            who += f", переслано з «{source}»"
        if kind:
            who += f" [{kind}]"
        lines = ["", "", "ПОВІДОМЛЕННЯ, НА ЯКЕ ВІДПОВІДАЮТЬ (від " + who + "):"]
        if body:
            if len(body) > REPLIED_CHARS:
                body = body[:REPLIED_CHARS] + "…"
            lines.append(f'"{body}"')
            if kind and kind not in ("фото", RICH_KIND):
                lines.append(f"(Сам вміст «{kind}» ти не бачиш — лише цей текст.)")
        elif kind == "фото":
            lines.append("(Підпису немає — дивись на саму картинку.)")
        else:
            lines.append(
                f"(Тексту немає{f' — це {kind}, якого ти не бачиш' if kind else ''}. "
                "Якщо просять переказати, пояснити чи оцінити саме це повідомлення — "
                "прямо скажи, що не бачиш його вмісту, і не підставляй замість нього "
                "інші повідомлення з чату.)"
            )
        quote = getattr(getattr(message, "quote", None), "text", None)
        if quote:
            lines.append(f'Людина цитує з нього саме цей фрагмент: "{quote}"')
        return "\n".join(lines)
    except Exception as e:
        config.log.warning(f"Quoted block failed: {e}")
        return ""


def replied_record(reply) -> str | None:
    """Текст для історії про повідомлення, на яке відповіли, або None — не записувати.

    Фото й стікери без тексту в історію не пишемо й зазвичай (шум), тож і тут ні."""
    body = message_body(reply)
    kind = media_kind(reply)
    if not body and kind in (None, "фото", "стікер"):
        return None
    prefix = f"[{kind}] " if kind else ""
    return prefix + (body or "(без тексту)")


def get_traits_block(user_id) -> str:
    """Профіль співрозмовника для промпту — лише дані.

    Як їх використовувати, каже context.j2: правила тону залежать від ролі й
    того, чи це Творець, а цього тут не видно.
    """
    traits = get_user_traits(user_id) if user_id else None
    # Порожній опис — це заглушка без даних (або профіль, стертий помилкою
    # моделі): нулі в шкалах читались би як «недружній, без гумору».
    if not traits or not traits.get("summary"):
        return ""

    tone = traits.get("tone") or {}
    style = traits.get("style") or {}
    topics = traits.get("topics") or []
    topics_txt = ", ".join(t.get("name") for t in topics if isinstance(t, dict) and t.get("name"))[:200]

    def f(x) -> str:
        return f"{float(x or 0):.2f}"

    return (
        f'Опис: {traits.get("summary", "")}\n'
        f"Теми: {topics_txt or '—'}\n"
        f'Тон: дружність {f(tone.get("friendliness"))}, сарказм {f(tone.get("sarcasm"))}, '
        f'токсичність {f(tone.get("toxicity"))}\n'
        f'Стиль: багатослівність {f(style.get("verbosity"))}, емодзі {f(style.get("emoji_usage"))}'
    )

def check_summary_request(text: str):
    # Regex to find N messages, K hours or M minutes
    # Examples: "що відбулось за останні 100 повідомлень", "що було за 5 годин", "підсумуй останні 30 хв"
    text = text.lower()
    if "що відбулось" not in text and "що було" not in text and "підсумуй" not in text:
        return None
    
    # Try to find N messages (повідомлень, повідомлення, повідомлення, пвд)
    m_match = re.search(r"(\d+)\s+(повідомл|повідом|пов|пвд|msg)", text)
    if m_match:
        return {"type": "messages", "value": min(int(m_match.group(1)), 2000)}
        
    # Try to find K hours (годин, години, година, год, h)
    h_match = re.search(r"(\d+)\s+(годин|годин|год|h)", text)
    if h_match:
        return {"type": "hours", "value": min(int(h_match.group(1)), 48)}

    # Try to find M minutes (хвилин, хвилини, хвилина, хв, m)
    min_match = re.search(r"(\d+)\s+(хвилин|хвил|хв|min|m)", text)
    if min_match:
        return {"type": "minutes", "value": min(int(min_match.group(1)), 2880)} # limit to 48 hours
        
    return None

# Тригери прямого звертання до бота. Бот реагує ЛИШЕ на явний виклик: таке
# звертання або відповідь на його власне повідомлення.
#
# Колись тут були ще й «прокоментуй», «що скажеш», «що думаєш» у відповідь на
# чуже повідомлення. Але люди кажуть це одне одному, і бот вривався в чужі
# розмови. «Ботяндра, що скажеш?» працює й без них — через звертання.
BOT_TRIGGERS = ["ботяндра", "ботяндрік", "пан бот"]


def should_reply(message):
    """Return True if bot should reply to the given message."""
    if not (message.text or message.caption):
        return False

    raw_text = (message.text or message.caption)
    text = raw_text.lower()

    if hasattr(message, 'reply_to_message') and message.reply_to_message:
        chat_id = message.chat.id if hasattr(message, 'chat') else None
        reply_to_message_id = message.reply_to_message.message_id

        if chat_id and is_bot_message(chat_id, reply_to_message_id):
            return True

    # Check for trigger words (initial contact)
    if any(trigger in text for trigger in BOT_TRIGGERS):
        return True

    return False
