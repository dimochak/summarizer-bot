"""Карикатура дня.

О 23:59 «Підсумки дня» виходять фото з карикатурою, а цифри й топ — у підписі.
Два кроки:
1. Підсумок: основна модель читає всі повідомлення дня, групує їх у теми й
   вибирає найцікавішу — де найбільше людей, реплік і реакцій, найсмішніше.
2. Сюжет: окремий короткий виклик перетворює цю тему на опис карикатури й
   коментар; gpt-image малює.
Учасники чату — лише узагальнені персонажі: обличчя передаються генератору
тільки на явне прохання людини («намалюй мене»), а тут ніхто не просив.

Ціна: ~$0.07 підсумок (до ~40k токенів дня) + ~$0.005 сюжет + ~$0.056 картинка.
Ліміти «намалюй» не чіпає: це щоденний пост, а не чиєсь прохання.
"""
from dataclasses import dataclass

from langchain_core.messages import HumanMessage, SystemMessage
from openai import BadRequestError
from pydantic import BaseModel, Field

import src.tools.config as config
from src.core.llm import get_structured_llm
from src.draw.handler import _usage_usd, render
from src.tools.db import add_message, db_call, get_messages_between, get_top_posts

# Весь день, але з запобіжником: ~120k символів кирилиці — це ~40k токенів
# (~$0.08 на вході). Звичайний день (700 повідомлень) влазить цілком; у
# рекордний решта береться рівномірно, пости з реакціями — завжди.
DAY_CHARS_BUDGET = 120_000
LINE_CHARS = 300
TOP_POSTS = 15
# Коментар іде в підпис до фото разом із цифрами й топом, а підпис — до 1024 символів.
CAPTION_CHARS = 160

TOPICS_SYSTEM = """Ти аналізуєш день українського чату друзів, щоб вибрати сюжет для
вечірньої карикатури.

Тобі дають ВСІ повідомлення за день у форматі «автор: текст», від ранку до вечора.
«↩ Ім'я» — відповідь на повідомлення цієї людини. Пости, що зібрали реакції,
позначені 🔥N (N — скільки людей відреагувало).

1. Згрупуй розмови в 3–7 тем: за reply-ланцюжками і за змістом.
   Службові повідомлення, стікери й поодинокі репліки без продовження — не теми.
2. Для кожної теми:
   - title — назва до 7 слів;
   - summary — 2–3 речення: що сталось, хто як реагував, чим скінчилось;
   - details — 2–5 конкретних деталей, які роблять тему впізнаваною: дотепні
     цитати (дослівно, коротко), абсурдні моменти, предмети, внутрішні жарти;
   - people — скільки різних людей брало участь.
3. best — номер (з 0) НАЙЦІКАВІШОЇ теми дня: найбільше людей і реплік, реакції 🔥,
   найсмішніше чи найабсурдніше. З кількох рівних — та, з якої вийде найкраща
   карикатура. Трагедія (загиблі, удари по людях) не може бути найцікавішою:
   з горя карикатур не малюють. Новини війни можна, якщо чат обговорював їх
   з побутовою іронією.
4. why — одним реченням, чому саме ця тема."""


class Topic(BaseModel):
    title: str = Field(description="Назва теми, до 7 слів")
    summary: str = Field(description="2–3 речення: що сталось, хто як реагував, чим скінчилось")
    details: list[str] = Field(default_factory=list, description="2–5 впізнаваних деталей і цитат")
    people: int = Field(default=0, description="Скільки різних людей брало участь")


class DayTopics(BaseModel):
    topics: list[Topic] = Field(default_factory=list)
    best: int = Field(default=0, description="Номер (з 0) найцікавішої теми")
    why: str = Field(default="", description="Чому саме ця тема, одним реченням")

    def best_topic(self) -> Topic | None:
        if not self.topics:
            return None
        return self.topics[self.best] if 0 <= self.best < len(self.topics) else self.topics[0]


CARTOON_SYSTEM = """Ти — ботяндра, дотепний український чат-бот. Щовечора ти малюєш
іронічну карикатуру на найцікавішу тему дня в чаті.

Тобі дають цю тему: назву, підсумок і деталі. Придумай карикатуру й коментар:
1. image_prompt — опис картинки англійською для генератора зображень.
   - Уся карикатура — про ЦЮ тему: одна дотепна сцена, як газетна карикатура,
     або комікс на 2–4 кадри. Побудуй її на конкретних деталях і цитатах теми,
     щоб учасники розмови впізнали її з першого погляду.
   - Стиль: мальована карикатура з гротеском і виразними емоціями, не фото.
   - Учасників чату малюй лише узагальненими персонажами (за роллю чи деталлю
     з розмови: «айтішник з ноутбуком», «власник песика»), без рис реальних людей.
     Реальних публічних осіб не зображуй — символізуй їх предметами чи алегоріями.
   - Тексту на картинці мінімум: заголовок, репліка чи 1–3 короткі написи
     українською. Наведи їх дослівно в лапках.
   - Без жорстокості, крові, загиблих і сексуальних сцен.
2. caption — один рядок українською, до 150 символів: іронічний коментар ботяндри
   до цієї теми. Без тегів @, без хештегів. Про себе — у чоловічому роді.
   Не переказуй image_prompt."""


class DailyCartoon(BaseModel):
    image_prompt: str = Field(description="Опис карикатури англійською для генератора")
    caption: str = Field(description="Іронічний коментар до теми українською, до 150 символів")


@dataclass
class Cartoon:
    image: bytes
    caption: str
    image_prompt: str


def enabled_for(chat_id: int) -> bool:
    return config.DAILY_CARTOON and chat_id in config.IMAGE_CHAT_IDS


def day_digest(rows: list[dict], reactions: dict[int, int], budget: int = DAY_CHARS_BUDGET) -> str:
    """Повідомлення дня рядками «автор 🔥N ↩ кому: текст» у межах бюджету символів.

    Якщо день не влазить, пости з реакціями йдуть завжди, решта — рівномірно
    по дню: інакше обрізаний з кінця список показав би моделі лише ранок."""
    authors = {r.get("message_id"): r.get("full_name") or "учасник" for r in rows}
    lines = []
    for r in rows:
        text = " ".join((r.get("text") or "").split())
        if not text or r.get("user_id") == config.BOT_USER_ID:
            continue
        if len(text) > LINE_CHARS:
            text = text[:LINE_CHARS] + "…"
        name = r.get("full_name") or "учасник"
        hot = r.get("message_id") in reactions
        fire = f" 🔥{reactions[r['message_id']]}" if hot else ""
        to = authors.get(r.get("reply_to_message_id"))
        reply = f" ↩ {to}" if to else ""
        lines.append((hot, f"{name}{fire}{reply}: {text}"))

    total = sum(len(line) + 1 for _, line in lines)
    if total <= budget:
        return "\n".join(line for _, line in lines)

    keep = [hot for hot, _ in lines]
    used = sum(len(line) + 1 for hot, line in lines if hot)
    rest = [i for i, (hot, _) in enumerate(lines) if not hot]
    if rest and used < budget:
        avg = (total - used) / len(rest)
        n = min(len(rest), max(1, int((budget - used) / avg)))
        step = len(rest) / n
        for k in range(n):
            keep[rest[int(k * step)]] = True
    return "\n".join(line for (_, line), k in zip(lines, keep, strict=True) if k)


def topic_brief(topic: Topic) -> str:
    details = "\n".join(f"- {d}" for d in topic.details)
    return f"ТЕМА: {topic.title}\n\nПІДСУМОК: {topic.summary}" + (f"\n\nДЕТАЛІ:\n{details}" if details else "")


async def day_topics(chat_id: int, start_ts: int, end_ts: int) -> DayTopics | None:
    """Крок 1: теми дня з усіх повідомлень і найцікавіша з них."""
    rows = await db_call(get_messages_between, chat_id, start_ts, end_ts)
    top = await db_call(get_top_posts, chat_id, start_ts, end_ts, TOP_POSTS)
    digest = day_digest(rows, {t["message_id"]: t["reactors"] for t in top})
    if not digest:
        return None
    llm = get_structured_llm(DayTopics, chat_id=chat_id, purpose="summary")
    return await llm.ainvoke([
        SystemMessage(content=TOPICS_SYSTEM),
        HumanMessage(content=f"ПОВІДОМЛЕННЯ ЗА ДЕНЬ:\n{digest}"),
    ])


async def plan_cartoon(chat_id: int, start_ts: int, end_ts: int) -> DailyCartoon | None:
    """Крок 2: карикатура на найцікавішу тему дня."""
    topics = await day_topics(chat_id, start_ts, end_ts)
    topic = topics.best_topic() if topics else None
    if topic is None:
        return None
    config.log.info(
        f"Daily cartoon: тема дня в чаті {chat_id} — «{topic.title}» "
        f"(з {len(topics.topics)}; {topics.why})"
    )
    llm = get_structured_llm(DailyCartoon, chat_id=chat_id, purpose="summary")
    return await llm.ainvoke([
        SystemMessage(content=CARTOON_SYSTEM),
        HumanMessage(content=topic_brief(topic)),
    ])


async def make_daily_cartoon(chat_id: int, start_ts: int, end_ts: int) -> Cartoon | None:
    """Карикатура дня або None — тоді пост виходить текстом. Винятків назовні не кидає."""
    try:
        plan = await plan_cartoon(chat_id, start_ts, end_ts)
        if plan is None:
            config.log.info(f"Daily cartoon: у чаті {chat_id} за день нема тем, пропускаю")
            return None
        image, usage = await render(plan.image_prompt, None)
    except BadRequestError as e:
        config.log.warning(f"Daily cartoon: OpenAI відхилив карикатуру в чаті {chat_id}: {e}")
        return None
    except Exception as e:
        config.log.exception(f"Daily cartoon: не вдалось намалювати в чаті {chat_id}: {e}")
        return None
    caption = " ".join(plan.caption.split())
    if len(caption) > CAPTION_CHARS:
        caption = caption[:CAPTION_CHARS].rstrip() + "…"
    config.log.info(f"Daily cartoon: намальовано для чату {chat_id}, {_usage_usd(usage)}")
    return Cartoon(image=image, caption=caption, image_prompt=plan.image_prompt)


async def remember_cartoon(chat_id: int, message_id: int, ts_utc: int, cartoon: Cartoon) -> None:
    """В історію — що намальовано: щоб «перемалюй з котом» у відповідь мало контекст."""
    try:
        await db_call(
            add_message, chat_id, message_id, config.BOT_USER_ID, None, "PanBot",
            f"[намалював: {cartoon.image_prompt[:300]}] {cartoon.caption}",
            None, ts_utc,
        )
    except Exception as e:
        config.log.warning(f"Daily cartoon: не вдалось записати в історію: {e}")
