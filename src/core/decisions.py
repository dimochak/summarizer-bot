"""OpenAI Decisions API (gpt-6-luna) — дешеві й швидкі рішення «так/ні» та «який варіант».

Замість тексту модель повертає ймовірності: $0.10 за 1M вхідних токенів,
вихід не тарифікується, відповідь за десяті частки секунди. Підходить для
фільтрів, які бот питає часто: чи кликати агента, чи спрацювало правило,
чи просять змінити картинку.

У SDK openai 2.x окремого методу ще немає, а 3.x — мажорне оновлення під
LangChain, тож ходимо через загальний client.post на той самий ендпоінт.
"""
import asyncio
from dataclasses import dataclass

from openai import AsyncOpenAI

import src.tools.config as config

_client: AsyncOpenAI | None = None


def _openai() -> AsyncOpenAI:
    global _client
    if _client is None:
        _client = AsyncOpenAI(api_key=config.OPENAI_API_KEY)
    return _client


@dataclass
class Choice:
    value: str
    description: str


def predicate(name: str, instructions: str) -> dict:
    return {"type": "predicate", "name": name, "instructions": instructions}


def choice(name: str, instructions: str, choices: list[Choice]) -> dict:
    return {
        "type": "choice",
        "name": name,
        "instructions": instructions,
        "choices": [{"value": c.value, "description": c.description} for c in choices],
    }


def text_input(text: str, image_data_url: str | None = None) -> list[dict]:
    """Спільний вхід для запитань: текст і, за потреби, картинка (data: URL)."""
    content: list[dict] = [{"type": "input_text", "text": text}]
    if image_data_url:
        content.append({"type": "input_image", "image_url": image_data_url, "detail": "low"})
    return [{"role": "user", "content": content}]


async def decide(input_items: list[dict] | str, questions: list[dict]) -> list[dict]:
    """Відповіді в порядку запитань. Кидає виняток на збій чи таймаут — вирішує той, хто питав."""
    result = await asyncio.wait_for(
        _openai().post(
            "/decisions",
            cast_to=object,
            body={"model": config.DECISIONS_MODEL, "input": input_items, "questions": questions},
        ),
        timeout=config.DECISIONS_TIMEOUT,
    )
    return result["answers"]


def probability_of(answer: dict, value: str | None = None) -> float:
    """Ймовірність «так» для predicate або конкретного варіанта для choice.

    Відмова моделі (refusal) — 0: хай вирішує запасний шлях."""
    kind = answer.get("type")
    if kind == "predicate":
        return float(answer.get("probability") or 0.0)
    if kind == "choice":
        for item in answer.get("probabilities") or []:
            if item.get("value") == value:
                return float(item.get("probability") or 0.0)
    return 0.0
