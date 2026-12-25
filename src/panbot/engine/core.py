import re

from langchain_core.globals import set_debug
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from openai import AsyncOpenAI

import src.tools.config as config
from src.core.llm import get_structured_llm, resolve_model_name, resolve_provider
from src.core import decisions
from src.panbot.prompts.factory import (
    render_context,
    render_human,
    render_static,
)
from src.panbot.history.manager import ChatContextHistory, HistoryWindow
from src.panbot.capabilities import describe_capabilities
from src.panbot.models import BotResponse, ReplyDecision
from src.panbot.vision import Image, with_image
from src.tools.config import log
from src.tools.db import db_call

# Точка кешу OpenAI: усе до неї записується в кеш і наступного разу читається
# за 0.05 ціни. Режим explicit — нічого, крім позначеного, у кеш не пишемо:
# хвіст і змінні блоки йдуть за звичайну ціну без доплати за запис.
CACHE_BREAKPOINT = {"mode": "explicit"}
CACHE_OPTIONS = {"mode": "explicit"}

_openai_client: AsyncOpenAI | None = None

# Повідомлення, що починається зі звертання на ім'я («ботяндра, …», «пан бот …»), —
# завжди виклик: стара модель-класифікатор відповідала на такі майже без винятків,
# а Decisions на коротких проханнях («ботяндра, банку») вагався.
# Лише кличні форми: «Ботяндрою користуюсь» чи «пан ботанік» — не звертання.
ADDRESS = re.compile(r"^\W*(?:ботяндр(?:а|о|ік|іку|ику)|пан\s+бот(?:е|у)?)(?!\w)", re.IGNORECASE)


def addresses_bot(text: str | None) -> bool:
    return bool(text and ADDRESS.match(text))


REPLY_INSTRUCTIONS = """Чат-бот у груповому чаті друзів. Повідомлення або називає бота на ім'я, або є
відповіддю на його повідомлення. Обери, що боту зробити. Текстом бот відповідає лише тоді, коли
від нього справді чекають відповіді; інакше ставить реакцію."""

REPLY_CHOICES = [
    decisions.Choice(
        "reply",
        "Відповісти текстом: від бота щось хочуть — питання, прохання, завдання, його думка, вибір, "
        "продовження розмови з ним. Навіть коротке звертання на ім'я з проханням — це відповідь: "
        "«ботяндра, банку», «ботяндра, ти тут?», «ботяндра, що на фото?», «ботяндра, X чи Y?», "
        "а також пряме звертання до бота у відповідь на його слова («спробуй ще раз», «обирай», "
        "«ти занадто серйозний», «боїшся, що тебе вимкнуть?»).",
    ),
    decisions.Choice(
        "react",
        "Лише реакція, без тексту: репліка не чекає відповіді бота — про бота в третій особі "
        "(«ботяндра сьогодні зірка»), розмова з іншими людьми (зокрема зі @згадками), згода, "
        "подяка, сміх, вигук, емодзі, коротка образа без змісту.",
    ),
]

REACTION_INSTRUCTIONS = "Якщо бот не відповідатиме текстом, яку реакцію поставити на це повідомлення?"
REACTION_CHOICES = [
    decisions.Choice("like", "👍 — репліка нормальна, доречна, дотепна, згода, подяка, сміх."),
    decisions.Choice("clown", "🤡 — безглузда маячня, порожня провокація, образа без змісту."),
]


def _openai() -> AsyncOpenAI:
    global _openai_client
    if _openai_client is None:
        _openai_client = AsyncOpenAI(api_key=config.OPENAI_API_KEY)
    return _openai_client


def _text_part(text: str, breakpoint: bool = False) -> dict:
    part = {"type": "input_text", "text": text}
    if breakpoint:
        part["prompt_cache_breakpoint"] = CACHE_BREAKPOINT
    return part


def _history_item(message: BaseMessage, breakpoint: bool = False) -> dict:
    if isinstance(message, AIMessage):
        return {"role": "assistant", "content": [{"type": "output_text", "text": message.content}]}
    return {"role": "user", "content": [_text_part(message.content, breakpoint)]}


def supports_explicit_cache(model: str) -> bool:
    """Явні точки кешу є лише в новіших моделях (GPT-5.6+); старі відхиляють запит з 400."""
    return model in config.EXPLICIT_CACHE_MODELS


def build_responses_input(
    static: str, history: HistoryWindow, context: str, human: str, image: Image | None,
    breakpoints: bool = True,
) -> list[dict]:
    """Запит для Responses API: незмінне → заморожена історія → хвіст → змінне → питання.

    Дві точки кешу: після незмінної частини (спрацьовує навіть у тредах) і
    після замороженої історії (вона закінчується повідомленням людини)."""
    items = [{"role": "developer", "content": [_text_part(static, breakpoint=breakpoints)]}]
    frozen = history.frozen
    for i, message in enumerate(frozen):
        items.append(_history_item(message, breakpoint=breakpoints and i == len(frozen) - 1))
    items += [_history_item(m) for m in history.tail]
    if context:
        items.append({"role": "developer", "content": [_text_part(context)]})
    current = [_text_part(human)]
    if image is not None:
        current.append({"type": "input_image", "image_url": image.data_url})
    items.append({"role": "user", "content": current})
    return items


def usage_line(model: str, usage) -> str:
    """Токени й оцінка вартості відповіді — щоб ефект кешу було видно в лозі."""
    if usage is None:
        return "usage: —"
    details = getattr(usage, "input_tokens_details", None)
    total_in = usage.input_tokens or 0
    read = getattr(details, "cached_tokens", 0) or 0
    write = getattr(details, "cache_write_tokens", 0) or 0
    out = usage.output_tokens or 0
    line = f"in {total_in} (кеш: читання {read}, запис {write}), out {out}"
    prices = config.MODEL_PRICES.get(model)
    if prices:
        plain = max(total_in - read - write, 0)
        usd = (
            plain * prices["input"]
            + read * prices["input"] * prices["cache_read"]
            + write * prices["input"] * prices["cache_write"]
            + out * prices["output"]
        ) / 1e6
        line += f", ≈${usd:.4f}"
    return line


class PanBotEngine:
    def __init__(self, debug: bool = False):
        if debug:
            set_debug(True)

    async def load_history(self, message) -> HistoryWindow:
        """Історія розмови для цього повідомлення: ланцюжок реплаїв або фон чату."""
        # Історію підставляємо самі, без RunnableWithMessageHistory. Той шар
        # існував лише заради цієї підстановки: зворотний бік — дозапис
        # відповіді в історію — у нас порожній, бо історія щоразу
        # перезбирається з БД.
        history = ChatContextHistory(
            chat_id=message.chat.id,
            current_message_id=message.message_id,
            reply_to_id=message.reply_to_message.message_id if message.reply_to_message else None,
        )
        # .messages — синхронна property, що ходить у БД: у потік її, щоб не
        # блокувати event loop.
        return await db_call(lambda: history.messages)

    async def generate_response(self, message, quoted_block: str, traits_block: str, user_name: str, user_message: str, custom_role: str = None, is_creator: bool = False, facts_block: str = "", image: Image | None = None, rule_block: str = "", history: list | None = None):
        chat_id = message.chat.id

        # Обробник будує історію заздалегідь, щоб віддати її й агенту фактів.
        if history is None:
            history = await self.load_history(message)
        if not isinstance(history, HistoryWindow):
            history = HistoryWindow(history)

        static = render_static(custom_role, describe_capabilities(chat_id))
        context = render_context(
            is_creator=is_creator,
            custom_role=custom_role,
            rule_block=rule_block,
            facts_block=facts_block,
            quoted_block=quoted_block,
            traits_block=traits_block,
        )
        human = render_human(
            user_name, user_message,
            has_image=image is not None,
            image_from_reply=bool(image and image.from_reply),
        )

        log.info(
            f"Invoking PanBotEngine for chat {chat_id}: "
            f"custom_role='{custom_role}', history={len(history)} msgs "
            f"(заморожено {history.frozen_count}), "
            f"facts={'yes' if facts_block else 'no'}, image={'yes' if image else 'no'}"
        )

        if resolve_provider(chat_id, "chat") == "openai":
            response = await self._openai_reply(static, history, context, human, image)
        else:
            response = await self._langchain_reply(chat_id, static, history, context, human, image)

        log.info(f"PanBotEngine result: {response}")
        return response

    async def _openai_reply(self, static, history, context, human, image) -> str:
        """Responses API напряму: лише так можна поставити точки кешу."""
        model = resolve_model_name("openai", "chat")
        explicit = supports_explicit_cache(model)
        kwargs = {}
        if config.OPENAI_REASONING_EFFORT:
            kwargs["reasoning"] = {"effort": config.OPENAI_REASONING_EFFORT}
        if explicit:
            kwargs["extra_body"] = {"prompt_cache_options": CACHE_OPTIONS}
        # Без явних точок порядок «незмінне → історія → змінне» однаково
        # допомагає автоматичному кешу старіших моделей.
        result = await _openai().responses.parse(
            model=model,
            input=build_responses_input(static, history, context, human, image, breakpoints=explicit),
            text_format=BotResponse,
            **kwargs,
        )
        log.info(f"PanBotEngine {model}: {usage_line(model, getattr(result, 'usage', None))}")
        parsed = result.output_parsed
        if parsed is None:
            raise RuntimeError("Модель не повернула відповідь за схемою")
        return parsed.response

    async def _langchain_reply(self, chat_id, static, history, context, human, image) -> str:
        """Gemini: той самий порядок, змінна частина — у поточному повідомленні.

        Gemini не приймає системних повідомлень посеред розмови."""
        current = f"{context}\n\n{human}" if context else human
        messages = [SystemMessage(content=static), *history, HumanMessage(content=with_image(current, image))]
        llm = get_structured_llm(BotResponse, chat_id=chat_id, purpose="chat")
        result = await llm.ainvoke(messages)
        return result.response

    async def should_reply_by_agent(
        self,
        message,
        user_message: str,
        reply_to_text: str | None,
        is_reply_to_bot: bool,
        has_trigger: bool,
    ) -> ReplyDecision:
        """Відповідати текстом чи лише поставити реакцію — через Decisions API.

        Раніше це був окремий виклик чат-моделі (gpt-6.2-sol) зі структурованою
        відповіддю. Decisions дає ймовірності за частки цента й десяті секунди.
        Збій — відповідаємо: мовчання на виклик гірше за зайву відповідь."""
        if addresses_bot(user_message):
            return ReplyDecision(reply=True)
        lines = [
            f"ПОВІДОМЛЕННЯ: {user_message[:2000]}",
            f"ЦЕ ВІДПОВІДЬ НА ПОВІДОМЛЕННЯ БОТА: {'так' if is_reply_to_bot else 'ні'}",
            f"У ПОВІДОМЛЕННІ БОТА КЛИЧУТЬ НА ІМ'Я: {'так' if has_trigger else 'ні'}",
        ]
        if reply_to_text:
            lines.append(f"ТЕКСТ, НА ЯКИЙ ВІДПОВІДАЮТЬ: {reply_to_text[:1000]}")
        try:
            answer, reaction_answer = await decisions.decide(
                decisions.text_input("\n".join(lines)),
                [
                    decisions.choice("action", REPLY_INSTRUCTIONS, REPLY_CHOICES),
                    decisions.choice("reaction", REACTION_INSTRUCTIONS, REACTION_CHOICES),
                ],
            )
        except Exception as e:
            log.warning(f"Reply decision: Decisions недоступний, відповідаю: {e!r}")
            return ReplyDecision(reply=True)

        if not answer.get("probabilities"):
            # Модель відмовилась оцінювати (refusal) — хай вирішує відповідь бота.
            log.info("Reply decision: Decisions відмовився оцінювати, відповідаю")
            return ReplyDecision(reply=True)
        p_reply = decisions.probability_of(answer, "reply")
        reply = p_reply >= config.REPLY_MIN_PROBABILITY
        clown = decisions.probability_of(reaction_answer, "clown")
        reaction = "🤡" if clown > decisions.probability_of(reaction_answer, "like") else "👍"
        log.info(f"Reply decision: p(відповідь)={p_reply:.2f} → {'текст' if reply else reaction}")
        return ReplyDecision(reply=reply, reaction=reaction)
