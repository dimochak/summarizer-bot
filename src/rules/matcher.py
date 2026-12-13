"""Автономні реакції за правилами, які Творець задав у чаті.

Сходинки від дешевої до дорогої:
    1. Без LLM: чи є правила, чи автор підходить, чи правило не на кулдауні.
       Для правил «на повідомлення Жені й Даші» це відсіює майже весь чат.
    2. Швидка дешева модель (gpt-5.4-nano / flash-lite): чи справді спрацювало.
    3. Лише тоді — звичайний ботяндра пише відповідь або ставить реакцію.

Це свідомий виняток із правила «бот реагує лише на явний виклик»: кожне
таке правило Творець вмикає руками.
"""
import asyncio
from datetime import datetime, timezone
from pathlib import Path

from langchain_core.prompts import PromptTemplate
from telegram.constants import ParseMode

import src.tools.config as config
from src.core.llm import get_structured_llm
from src.panbot.formatting import format_telegram_html
from src.rules.models import RuleMatch
from src.tools.db import (
    add_message,
    claim_rule_fire,
    db_call,
    get_active_rules,
    get_custom_role,
    get_last_messages,
)
from src.tools.utils import utc_ts

CONTEXT_MESSAGES = 6
MIN_TEXT_LENGTH = 3

_MATCH_TEMPLATE = PromptTemplate.from_template(
    (Path(__file__).parent / "templates" / "match_rule.j2").read_text(encoding="utf-8"),
    template_format="jinja2",
)

_background: set[asyncio.Task] = set()

# Скільки разів за день уже кликали дешеву модель: {(chat_id, день): n}.
# У памʼяті, а не в БД: після деплою лічильник обнуляється, але це запобіжник
# від зациклення чи раптового наплаву, а не облік.
_checks: dict[tuple[int, str], int] = {}


def _take_check_slot(chat_id: int, day: str) -> bool:
    key = (chat_id, day)
    used = _checks.get(key, 0)
    if used >= config.RULES_MAX_CHECKS_PER_DAY:
        if used == config.RULES_MAX_CHECKS_PER_DAY:
            config.log.warning(f"Rules: chat {chat_id} — денна стеля перевірок вичерпана")
            _checks[key] = used + 1  # попереджаємо один раз
        return False
    # Старі дні не тримаємо.
    for old in [k for k in _checks if k[1] != day]:
        del _checks[old]
    _checks[key] = used + 1
    return True


def candidate_rules(rules: list[dict], author_id: int | None, now_ts: int, day: str) -> list[dict]:
    """Правила, які в принципі можуть спрацювати — без жодного виклику LLM."""
    result = []
    for r in rules:
        if r["user_ids"] and author_id not in r["user_ids"]:
            continue
        if r["last_fired_utc"] > now_ts - r["cooldown_seconds"]:
            continue
        if r["fired_day"] == day and r["fired_count"] >= r["daily_limit"]:
            continue
        result.append(r)
    return result


def _context(rows: list[dict], current_message_id: int) -> str:
    lines = []
    for r in rows:
        if r["message_id"] == current_message_id or not r["text"]:
            continue
        who = "Ботяндра" if r["user_id"] == config.BOT_USER_ID else (
            r["full_name"] or r["username"] or "Учасник"
        )
        lines.append(f"{who}: {r['text'][:300]}")
    return "\n".join(lines[-CONTEXT_MESSAGES:])


async def match_rule(chat_id: int, rules: list[dict], author: str, text: str, context: str) -> dict | None:
    prompt = _MATCH_TEMPLATE.format(rules=rules, author=author, text=text, context=context)
    llm = get_structured_llm(RuleMatch, chat_id=chat_id, purpose="rules")
    result = await llm.ainvoke(prompt)

    by_id = {r["id"]: r for r in rules}
    rule = by_id.get(result.rule_id) if result.rule_id is not None else None
    config.log.info(
        f"Rules: chat {chat_id} — {len(rules)} кандидат(ів), "
        f"{'правило #' + str(rule['id']) if rule else 'не спрацювало'}: {result.reason[:150]}"
    )
    return rule


async def _act(message, rule: dict) -> None:
    if rule["action"] == "reaction":
        await message.set_reaction(rule["reaction"])
        return

    # Імпорт тут: handlers імпортує цей модуль, а движок живе там.
    from src.panbot.helpers import get_traits_block
    from src.tools.handlers import panbot_engine, CREATOR_USER_ID

    chat_id = message.chat.id
    user = message.from_user
    rule_block = (
        "ТЕБЕ НЕ КЛИКАЛИ — ти втручаєшся в розмову сам, за правилом, яке задав твій Творець.\n"
        f"Ситуація: {rule['condition']}\n"
        f"Що зробити: {rule['instruction'] or 'відреагуй у своєму стилі'}\n"
        "Відповідай автору поточного повідомлення коротко — 1–2 речення. "
        "Не згадуй ні правило, ні Творця."
    )
    response = await panbot_engine.generate_response(
        message=message,
        quoted_block="",
        traits_block=await db_call(get_traits_block, user.id if user else 0),
        user_name=user.full_name if user else "Учасник",
        user_message=message.text or message.caption or "",
        custom_role=await db_call(get_custom_role, chat_id),
        is_creator=bool(user and user.id == CREATOR_USER_ID),
        rule_block=rule_block,
    )
    sent = await message.reply_text(format_telegram_html(response), parse_mode=ParseMode.HTML)
    # В історію — щоб відповідь на цю репліку йшла звичайним шляхом «відповідь боту».
    await db_call(
        add_message,
        chat_id,
        sent.message_id,
        config.BOT_USER_ID,
        None,
        "PanBot",
        response,
        message.message_id,
        utc_ts(datetime.now(timezone.utc)),
    )


async def check_rules(message) -> None:
    """Повна перевірка одного повідомлення. Будь-який збій — тихо в лог."""
    try:
        text = (message.text or message.caption or "").strip()
        user = message.from_user
        if len(text) < MIN_TEXT_LENGTH or user is None or getattr(user, "is_bot", False):
            return

        chat_id = message.chat.id
        now = datetime.now(timezone.utc)
        now_ts = utc_ts(now)
        day = now.astimezone(config.KYIV).date().isoformat()

        rules = await db_call(get_active_rules, chat_id)
        candidates = candidate_rules(rules, user.id, now_ts, day)
        if not candidates or not _take_check_slot(chat_id, day):
            return

        recent = await db_call(get_last_messages, chat_id, CONTEXT_MESSAGES + 1)
        rule = await match_rule(
            chat_id, candidates, user.full_name, text, _context(recent, message.message_id)
        )
        if rule is None:
            return

        if not await db_call(claim_rule_fire, rule["id"], now_ts, day):
            return  # хтось щойно випередив, або кулдаун

        config.log.info(f"Rules: chat {chat_id} msg {message.message_id} — спрацювало #{rule['id']}")
        await _act(message, rule)
    except Exception as e:
        config.log.exception(f"Rules: перевірка повідомлення впала: {e}")


def schedule_rules(context, message) -> None:
    """У фоні: дешевий фільтр не має затримувати обробку інших апдейтів."""
    coroutine = check_rules(message)
    application = getattr(context, "application", None)
    if application is not None:
        application.create_task(coroutine, name=f"rules:{message.chat.id}")
        return
    task = asyncio.create_task(coroutine)
    _background.add(task)
    task.add_done_callback(_background.discard)
