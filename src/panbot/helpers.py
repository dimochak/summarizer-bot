import tiktoken
import re
from src.tools.db import is_bot_message, get_user_traits
import src.tools.config as config

try:
    _encoder = tiktoken.encoding_for_model(config.OPENAI_MODEL_NAME)
except KeyError:
    _encoder = tiktoken.get_encoding("cl100k_base")

def get_quoted_block(message) -> str:
    try:
        if getattr(message, "reply_to_message", None):
            quoted = message.quote.text if hasattr(message, "quote") and message.quote else ""
            if not quoted:
                quoted = message.reply_to_message.text or ""
            return f'\n\nЦитований фрагмент бота (додатковий контекст):\n"{quoted}"'
    except Exception:
        pass
    return ""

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
