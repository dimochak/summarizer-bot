"""Шаблони запиту до моделі відповіді.

Порядок важливий для кешу OpenAI: кеш працює лише на незмінному ПОЧАТКУ
запиту. Тому запит складається з трьох шарів:

    static.j2   — хто бот, стиль, правила, можливості чату. Однакове для всіх
                  звернень у чаті (змінюється лише з кастомною роллю).
    історія     — повідомлення чату (див. history/manager.py: заморожена
                  частина + хвіст).
    context.j2  — усе, що залежить від конкретного звернення: Творець, правило,
                  факти агента, цитата, профіль людини.
    human.j2    — поточне повідомлення.

Раніше змінні блоки стояли в системному промпті перед історією, і з кешу не
читалось нічого, зате весь запит щоразу записувався в кеш за 1.25 ціни.
"""
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from langchain_core.prompts import PromptTemplate

_TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
_env = Environment(
    loader=FileSystemLoader(_TEMPLATES),
    undefined=StrictUndefined,
    keep_trailing_newline=False,
    autoescape=False,
)


def render_static(custom_role: str, capabilities: str) -> str:
    return _env.get_template("static.j2").render(
        custom_role=custom_role or "", capabilities=capabilities
    ).strip()


def render_context(
    *,
    is_creator: bool,
    custom_role: str,
    rule_block: str,
    facts_block: str,
    quoted_block: str,
    traits_block: str,
) -> str:
    return _env.get_template("context.j2").render(
        is_creator=is_creator,
        custom_role=custom_role or "",
        rule_block=rule_block or "",
        facts_block=facts_block or "",
        quoted_block=quoted_block or "",
        traits_block=traits_block or "",
    ).strip()


def render_human(user_name: str, user_message: str, has_image: bool, image_from_reply: bool) -> str:
    return _env.get_template("human.j2").render(
        user_name=user_name,
        user_message=user_message,
        has_image=has_image,
        image_from_reply=image_from_reply,
    ).strip()


def get_reply_decision_prompt():
    template = (_TEMPLATES / "reply_decision.j2").read_text(encoding="utf-8")
    return PromptTemplate.from_template(
        template,
        template_format="jinja2",
    )
