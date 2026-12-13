"""Керування правилами з чату: «ботяндра, нове правило: …», «правила», «видали правило 3».

Задавати правила може лише Творець — як і кастомну роль. Інакше будь-хто
міг би налаштувати бота цькувати сусіда.
"""
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from langchain_core.prompts import PromptTemplate

import src.tools.config as config
from src.core.llm import get_structured_llm
from src.rules.models import ParsedRule
from src.tools.db import (
    add_rule,
    db_call,
    deactivate_rule,
    get_active_rules,
    list_chat_participants,
)
from src.tools.utils import utc_ts

CREATOR_USER_ID = 229953580

_BOT = r"(?:ботяндр\w*|пан\s+бот)"
_LEAD = rf"^\s*{_BOT}[\s,:!.]+"

CREATE_PATTERN = re.compile(
    _LEAD + r"(?:нове|додай|запам['ʼ’]?ятай)\s+правило\s*[:\-—]?\s*(?P<body>.+)$",
    re.IGNORECASE | re.DOTALL,
)
LIST_PATTERN = re.compile(
    _LEAD + r"(?:які\s+(?:в\s+тебе\s+|у\s+тебе\s+)?правила|покажи\s+правила|список\s+правил|правила)"
    r"\s*[?.!]*\s*$",
    re.IGNORECASE,
)
DELETE_PATTERN = re.compile(
    _LEAD + r"(?:видали|прибери|скасуй|вимкни)\s+правило\s*(?:№|#)?\s*(?P<id>\d+)\s*[.!]*\s*$",
    re.IGNORECASE,
)

_PARSE_TEMPLATE = PromptTemplate.from_template(
    (Path(__file__).parent / "templates" / "parse_rule.j2").read_text(encoding="utf-8"),
    template_format="jinja2",
)


def is_rule_command(text: str) -> bool:
    return bool(
        CREATE_PATTERN.match(text) or LIST_PATTERN.match(text) or DELETE_PATTERN.match(text)
    )


def _who(rule: dict) -> str:
    return rule.get("target_names") or "будь-хто"


def _what(rule: dict) -> str:
    if rule["action"] == "reaction":
        return f"реакція {rule['reaction']}"
    return f"відповідь: {rule['instruction']}" if rule["instruction"] else "відповідь"


def _limits_line() -> str:
    hours = config.RULE_COOLDOWN_SECONDS / 3600
    every = "раз на годину" if hours == 1 else f"раз на {hours:g} год"
    return f"Не частіше ніж {every}, до {config.RULE_DAILY_LIMIT} разів на день."


def format_rules(rules: list[dict]) -> str:
    if not rules:
        return "Правил поки немає. Додати: «ботяндра, нове правило: …»"
    lines = ["Мої правила в цьому чаті:"]
    for r in rules:
        lines.append(f"#{r['id']} — {r['condition']}\n   кого: {_who(r)}; {_what(r)}")
    lines.append("Прибрати: «ботяндра, видали правило N»")
    return "\n".join(lines)


def _participants_table(rows: list[dict]) -> str:
    return "\n".join(
        f"{r['user_id']} | {r['full_name'] or '—'} | "
        f"{'@' + r['username'] if r['username'] else '—'} | {r['messages_count']}"
        for r in rows
    )


async def parse_rule(chat_id: int, author_name: str, rule_text: str) -> tuple[ParsedRule, dict]:
    """Розбір правила основною моделлю. Повертає й мапу user_id → учасник."""
    since = int((datetime.now(timezone.utc) - timedelta(days=30)).timestamp())
    participants = await db_call(list_chat_participants, chat_id, since)
    prompt = _PARSE_TEMPLATE.format(
        author_name=author_name,
        rule_text=rule_text,
        participants=_participants_table(participants) or "—",
    )
    llm = get_structured_llm(ParsedRule, chat_id=chat_id, purpose="chat")
    parsed = await llm.ainvoke(prompt)
    return parsed, {p["user_id"]: p for p in participants}


async def _create(message, body: str) -> str:
    chat_id = message.chat.id
    author = message.from_user.full_name if message.from_user else "Творець"
    parsed, people = await parse_rule(chat_id, author, body.strip())

    if not parsed.understood or not parsed.condition:
        return f"Не записав: {parsed.problem or 'не зрозумів, коли саме реагувати'}."

    # Імʼя без знайденого учасника — не можна мовчки перетворювати на «будь-кого»:
    # таке правило ганяло б фільтр по всьому чату й тролило б не тих.
    missing = [t.name for t in parsed.targets if t.user_id not in people]
    if missing:
        return (
            f"Не записав: не знайшов серед учасників чату — {', '.join(missing)}. "
            "Назви людей так, як вони підписані в чаті."
        )
    user_ids = list(dict.fromkeys(t.user_id for t in parsed.targets))
    if parsed.action == "reaction" and not parsed.reaction:
        return "Не записав: не зрозумів, яку реакцію ставити."

    names = ", ".join(
        people[uid]["full_name"] or f"@{people[uid]['username']}" for uid in user_ids
    )
    rule_id = await db_call(
        add_rule,
        chat_id,
        message.from_user.id if message.from_user else None,
        utc_ts(datetime.now(timezone.utc)),
        body.strip(),
        parsed.condition,
        parsed.action,
        parsed.instruction if parsed.action == "reply" else "",
        parsed.reaction if parsed.action == "reaction" else None,
        user_ids,
        names,
        config.RULE_COOLDOWN_SECONDS,
        config.RULE_DAILY_LIMIT,
    )
    config.log.info(f"Rules: chat {chat_id} — створено правило #{rule_id} ({parsed.action})")
    rule = {"target_names": names, "action": parsed.action, "reaction": parsed.reaction,
            "instruction": parsed.instruction}
    return (
        f"Записав правило #{rule_id}: {parsed.condition}\n"
        f"Кого стосується: {_who(rule)}. Що роблю: {_what(rule)}.\n"
        f"{_limits_line()}"
    )


async def handle_rule_command(message) -> bool:
    """True, якщо повідомлення було командою правил і на нього вже відповіли."""
    text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
    if not is_rule_command(text):
        return False

    user_id = message.from_user.id if message.from_user else 0
    if user_id != CREATOR_USER_ID:
        await message.reply_text("Правила мені задає лише Творець.")
        return True

    chat_id = message.chat.id
    try:
        if m := CREATE_PATTERN.match(text):
            reply = await _create(message, m.group("body"))
        elif m := DELETE_PATTERN.match(text):
            rule_id = int(m.group("id"))
            done = await db_call(deactivate_rule, chat_id, rule_id)
            reply = f"Правило #{rule_id} видалив." if done else f"Правила #{rule_id} тут немає."
        else:
            reply = format_rules(await db_call(get_active_rules, chat_id))
    except Exception as e:
        config.log.exception(f"Rules: команда в чаті {chat_id} впала: {e}")
        reply = "Не вийшло — щось зламалось. Спробуй ще раз пізніше."

    await message.reply_text(reply)
    return True
