"""Схеми для розбору правила й рішення дешевого фільтра."""
from typing import Literal

from pydantic import BaseModel, Field

# Лише реакції, які Telegram дозволяє ботам (перевіряється в тестах).
Reaction = Literal[
    "👍", "👎", "❤", "🔥", "🤡", "😁", "🤣", "💩", "🤔", "🙈",
    "🗿", "😢", "🤯", "👀", "🥱", "🤨", "😈", "🤝", "🫡", "🍾",
]


class Target(BaseModel):
    name: str = Field(description="Імʼя так, як воно в тексті правила")
    user_id: int | None = Field(description="user_id зі списку учасників або null")


class ParsedRule(BaseModel):
    understood: bool = Field(
        description="true, якщо з тексту зрозуміло, коли і як реагувати, і правило допустиме"
    )
    problem: str = Field(
        default="",
        description="Якщо understood=false — коротко, чого бракує або чому таке правило не можна",
    )
    condition: str = Field(
        default="",
        description=(
            "Самодостатній опис ситуації, коли спрацьовувати. Займенники замінено "
            "іменами («мене» → імʼя автора правила). Його читатиме фільтр без жодного "
            "іншого контексту."
        ),
    )
    targets: list["Target"] = Field(
        default_factory=list,
        description=(
            "Ті, ЧИЇ повідомлення мають запускати правило — кожне імʼя з тексту правила "
            "окремо, з user_id зі списку учасників або null, якщо такої людини там немає. "
            "Порожньо — лише якщо правило справді про будь-кого. Людей, яких тільки "
            "згадують у контексті, сюди НЕ включай."
        ),
    )
    action: Literal["reply", "reaction"] = Field(
        default="reply",
        description="reply — написати репліку; reaction — лише поставити емодзі",
    )
    instruction: str = Field(
        default="",
        description="Для reply: як саме відповідати (тон, про що). Для reaction — порожньо.",
    )
    reaction: Reaction | None = Field(
        default=None, description="Для reaction: який емодзі ставити"
    )


class RuleMatch(BaseModel):
    rule_id: int | None = Field(
        description="Номер правила, умова якого справді виконана, або null"
    )
    reason: str = Field(description="Коротко чому — для логів")
