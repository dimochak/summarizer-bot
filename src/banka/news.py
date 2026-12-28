"""Банка на новини: чи вже скидали цю новину в чат.

Кроки, від дешевого до дорожчого:
1. Відбір без LLM: пересилання з каналу, посилання, підпис до медіа, довгий текст.
2. Decisions: новина чи балачка (пересилання з каналу — новина без питань).
3. Ембединг тексту без посилань: вектор адреси схожий на будь-яку іншу адресу.
4. Пошук оригіналу серед новин інших людей за BANKA_WINDOW_HOURS:
   те саме посилання; те саме прев'ю медіа чи майже дослівний текст;
   інакше до п'яти найближчих за косинусом — суддя Decisions.
5. «Чи дізнається читач оригіналу щось важливе нове?» — оновлення ситуації
   (міст закрили вже в обидва боки, підтвердили кількість) банкою не є.

Косинус сам банку не вирішує: на тижні реальних новин чату повтори, переказані
іншими словами чи іншою мовою, мали 0.6–0.77 — як і різні новини на ту саму
тему. Тому він лише відбирає кандидатів для судді.
"""
import math
import re
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from openai import AsyncOpenAI

import src.tools.config as config
from src.banka.media import distance
from src.core import decisions

log = config.log

URL = re.compile(r"https?://\S+")

MIN_PLAIN_CHARS = 80     # коротші репліки без посилань і медіа — майже завжди балачка
MIN_CAPTION_CHARS = 20
CLASSIFY_CHARS = 500     # для «новина чи ні» досить початку
EMBED_MIN_CHARS = 20
EMBED_MAX_CHARS = 6000
TOP_CANDIDATES = 5
MEDIA_SAME_DISTANCE = 4  # прев'ю відрізняється на кілька бітів — той самий кадр

_TRACKING = re.compile(r"^(utm_|fbclid|gclid|si$|igsh|igshid|ref$|ref_src|feature$|s$|t$)")

KIND_LABEL = {"video": "[відео]", "photo": "[фото]", "animation": "[гіфка]", "document": "[фото]"}

NEWS_INSTRUCTIONS = (
    "Повідомлення з групового чату друзів. Чи це НОВИНА — переслана або переказана інформація "
    "про подію, факт, заяву, статтю чи матеріал з медіа/каналу (зокрема посилання на новину, допис з каналу, "
    "репост із джерелом)? НЕ новина: репліка в розмові, думка, жарт, питання, суперечка, особисте, "
    "коментар до чужого поста, посилання на мем, музику чи товар без новинного змісту."
)

JUDGE_INSTRUCTIONS = (
    "Новий пост і кілька попередніх постів з того самого чату. Чи новий пост — ПОВТОР («баян») одного з кандидатів? "
    "Повтор — той самий зміст: та сама новина чи заява, яку просто переказали чи переслали з іншого джерела, "
    "іншою мовою чи іншими словами, і нового в ній немає. "
    "НЕ повтор, навіть якщо подія та сама: відео, фото чи кадри події, про яку раніше була лише текстова новина; "
    "розбір, аналітика, візуалізація; оновлення з новими фактами (нові цифри, підтвердження, наслідки, реакція влади, "
    "рішення суду); чиясь реакція чи коментар на подію. Позначка [відео]/[фото]/[текст] — тип поста: відео події "
    "після текстової новини чи фото про неї — новий матеріал, не повтор. "
    "Та сама тема — теж не повтор: різні обстріли, різні заяви, різні дні."
)

NEW_INFO_INSTRUCTIONS = (
    "Оригінал і пізніший пост про ту саму подію. Уяви читача, який уже прочитав оригінал. Чи дізнається він із пізнішого "
    "поста щось ВАЖЛИВЕ нове — таке, що змінює картину події: стан змінився (закрили в один бік → тепер в обидва; "
    "загроза → удар; заява → рішення), інший масштаб чи кількість, підтвердження чи спростування, нові наслідки, "
    "чиясь реакція, рішення суду, новий учасник? "
    "НЕ важливе нове: та сама новина з іншого джерела чи іншою мовою; детальніший переказ того самого (суми, "
    "уточнення, цитата, процедура, «кабмін погодив»), якщо суть не змінилась; емодзі, підписи й реклама каналів."
)


@dataclass
class Post:
    message_id: int
    user_id: int | None
    ts_utc: int
    kind: str
    text: str
    urls: list[str] = field(default_factory=list)
    media_hash: int | None = None
    embedding: list[float] | None = None
    reply_to_message_id: int | None = None

    @classmethod
    def from_row(cls, row: dict) -> "Post":
        return cls(
            message_id=row["message_id"],
            user_id=row["user_id"],
            ts_utc=row["ts_utc"],
            kind=row["kind"],
            text=row["text"] or "",
            urls=list(row["urls"] or []),
            media_hash=row["media_hash"],
            embedding=list(row["embedding"]) if row["embedding"] else None,
            reply_to_message_id=row["reply_to_message_id"],
        )


@dataclass
class Verdict:
    original: Post
    reason: str                 # url | media | near_identical | judge
    similarity: float
    p_duplicate: float | None
    p_new_info: float | None


# --- відбір без LLM ---

def norm_url(url: str) -> str:
    url = url.rstrip(").,!?»\"'")
    parts = urlsplit(url)
    host = parts.netloc.lower().removeprefix("www.").removeprefix("m.")
    query = [(k, v) for k, v in parse_qsl(parts.query) if not _TRACKING.match(k)]
    return urlunsplit(("", host, parts.path.rstrip("/"), urlencode(query), "")).lstrip("/")


def _matchable(url: str) -> bool:
    """t.me/<канал> і боти — підписи каналів під кожним дописом, а не матеріал."""
    host, _, path = url.partition("/")
    if host == "t.me" and "/" not in path:
        return False
    return "bot" not in url.lower()


def extract_urls(text: str) -> list[str]:
    return sorted({u for u in (norm_url(m) for m in URL.findall(text or "")) if _matchable(u)})


def from_channel(message) -> bool:
    origin = getattr(message, "forward_origin", None)
    return getattr(origin, "type", None) == "channel"


def is_candidate(text: str | None, *, has_media: bool, forwarded_from_channel: bool) -> bool:
    body = (text or "").strip()
    if not body or body.startswith("/"):
        return False
    if forwarded_from_channel or has_media:
        return len(body) >= MIN_CAPTION_CHARS or bool(URL.search(body))
    return bool(URL.search(body)) or len(body) >= MIN_PLAIN_CHARS


# --- моделі ---

_client: AsyncOpenAI | None = None


def _openai() -> AsyncOpenAI:
    global _client
    if _client is None:
        _client = AsyncOpenAI(api_key=config.OPENAI_API_KEY)
    return _client


async def news_probability(text: str) -> float:
    answer, = await decisions.decide(
        decisions.text_input(text.strip()[:CLASSIFY_CHARS]),
        [decisions.predicate("news", NEWS_INSTRUCTIONS)],
    )
    return decisions.probability_of(answer)


async def embed(text: str) -> list[float] | None:
    """Нормований вектор тексту без посилань або None, якщо тексту замало."""
    stripped = URL.sub("", text or "").strip()[:EMBED_MAX_CHARS]
    if len(stripped) < EMBED_MIN_CHARS:
        return None
    resp = await _openai().embeddings.create(model=config.BANKA_EMBED_MODEL, input=stripped)
    vector = resp.data[0].embedding
    norm = math.sqrt(sum(x * x for x in vector)) or 1.0
    return [x / norm for x in vector]


def cosine(a: list[float], b: list[float]) -> float:
    """Вектори нормовані під час запису, тож косинус — це скалярний добуток."""
    return sum(x * y for x, y in zip(a, b))


def _ts(ts_utc: int) -> str:
    return datetime.fromtimestamp(ts_utc, config.KYIV).strftime("%d.%m %H:%M")


def _label(post: Post) -> str:
    return KIND_LABEL.get(post.kind, "[текст]")


async def _new_info_probability(original: Post, post: Post) -> float:
    text = (
        f"ОРИГІНАЛ {_label(original)} ({_ts(original.ts_utc)}):\n{original.text[:1500]}\n\n"
        f"ПІЗНІШИЙ ПОСТ {_label(post)} ({_ts(post.ts_utc)}):\n{post.text[:1500]}"
    )
    answer, = await decisions.decide(
        decisions.text_input(text), [decisions.predicate("new_info", NEW_INFO_INSTRUCTIONS)]
    )
    return decisions.probability_of(answer)


async def _judge(post: Post, top: list[tuple[float, Post]]) -> tuple[int | None, float]:
    """(індекс кандидата або None, його ймовірність)."""
    lines = [f"НОВИЙ ПОСТ {_label(post)} ({_ts(post.ts_utc)}):\n{post.text[:1500]}\n\nКАНДИДАТИ:"]
    for n, (_, other) in enumerate(top, 1):
        lines.append(f"[{n}] {_label(other)} ({_ts(other.ts_utc)}): {other.text[:1000]}")
    choices = [decisions.Choice(f"c{n}", f"Повтор кандидата [{n}]") for n in range(1, len(top) + 1)]
    choices.append(decisions.Choice("none", "Жоден кандидат — це інша новина."))
    answer, = await decisions.decide(
        decisions.text_input("\n\n".join(lines)),
        [decisions.choice("duplicate", JUDGE_INSTRUCTIONS, choices)],
    )
    best = max(
        (c.value for c in choices),
        key=lambda v: decisions.probability_of(answer, v),
    )
    p = decisions.probability_of(answer, best)
    if best == "none":
        return None, p
    return int(best[1:]) - 1, p


async def find_original(post: Post, recent: list[Post]) -> Verdict | None:
    """Оригінал, який повторює пост, або None. Шукаємо лише серед чужих новин:
    власний повтор — не банка, як і відповідь на сам оригінал (це обговорення)."""
    window = config.BANKA_WINDOW_HOURS * 3600
    pool = sorted(
        (
            o for o in recent
            if o.message_id != post.message_id
            and o.user_id != post.user_id
            and 0 <= post.ts_utc - o.ts_utc <= window
            and o.message_id != post.reply_to_message_id
        ),
        key=lambda o: o.ts_utc,
    )
    if not pool:
        return None

    # Те саме посилання — той самий матеріал. Перший у часі — оригінал.
    urls = set(post.urls)
    if urls:
        for other in pool:
            if urls & set(other.urls):
                log.info(f"Banka: msg {post.message_id} — те саме посилання, що в {other.message_id}")
                return Verdict(other, "url", 1.0, None, None)

    scored: list[tuple[float, Post]] = []
    if post.embedding:
        scored = sorted(
            ((cosine(post.embedding, o.embedding), o) for o in pool if o.embedding),
            key=lambda pair: pair[0],
            reverse=True,
        )

    # Той самий кадр-прев'ю чи майже дослівний текст: повтор, якщо нічого не додали.
    strong: tuple[str, float, Post] | None = None
    if post.media_hash is not None:
        by_id = {o.message_id: s for s, o in scored}
        for other in pool:
            if other.media_hash is None or distance(post.media_hash, other.media_hash) > MEDIA_SAME_DISTANCE:
                continue
            sim = by_id.get(other.message_id)
            # Порожні прев'ю (чорний кадр) збігаються в різних відео — тож за
            # наявності тексту вимагаємо, щоб і він був хоч трохи схожий.
            if sim is None and post.embedding and other.embedding:
                continue
            if sim is not None and sim < config.BANKA_COS_CANDIDATE:
                continue
            strong = ("media", sim if sim is not None else 1.0, other)
            break
    if strong is None and scored and scored[0][0] >= config.BANKA_COS_NEAR_IDENTICAL:
        strong = ("near_identical", scored[0][0], scored[0][1])
    if strong is not None:
        reason, sim, other = strong
        p_new = await _new_info_probability(other, post)
        log.info(
            f"Banka: msg {post.message_id} — {reason} з {other.message_id} (cos {sim:.2f}), "
            f"p(важливе нове)={p_new:.2f}"
        )
        if p_new < config.BANKA_NEW_INFO_MAX_PROBABILITY:
            return Verdict(other, reason, sim, None, p_new)
        return None

    top = [(s, o) for s, o in scored[:TOP_CANDIDATES] if s >= config.BANKA_COS_CANDIDATE]
    if not top:
        return None
    index, p_dup = await _judge(post, top)
    if index is None or p_dup < config.BANKA_DUP_MIN_PROBABILITY:
        log.info(
            f"Banka: msg {post.message_id} — {len(top)} кандидатів (найближчий cos {top[0][0]:.2f}), "
            f"суддя: не повтор (p={p_dup:.2f})"
        )
        return None
    sim, other = top[index]
    p_new = await _new_info_probability(other, post)
    log.info(
        f"Banka: msg {post.message_id} — суддя: повтор {other.message_id} (cos {sim:.2f}, p={p_dup:.2f}), "
        f"p(важливе нове)={p_new:.2f}"
    )
    if p_new >= config.BANKA_NEW_INFO_MAX_PROBABILITY:
        return None
    return Verdict(other, "judge", sim, p_dup, p_new)
