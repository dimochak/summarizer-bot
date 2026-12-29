import os
from urllib.parse import urlsplit, urlunsplit
from loguru import logger
import logging
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

load_dotenv()

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
OPENAI_API_KEY = os.environ["OPENAI_API_KEY"]

TZ = os.getenv("TZ", "Europe/Kyiv")
GEMINI_MODEL_NAME = os.getenv("GEMINI_MODEL_NAME", "gemini-2.5-flash")
OPENAI_MODEL_NAME = os.getenv("OPENAI_MODEL_NAME", "gpt-6.2-sol")
# Глибина міркувань для всіх викликів OpenAI, крім правил (у них своя).
# Моделі 6.x без явного значення міркують на «medium» — секунди зайвого
# очікування в чаті, а gpt-6.2-sol ще й не приймає «none». Порожнє значення —
# не передавати параметр зовсім (для моделей без reasoning, як-от gpt-4o).
OPENAI_REASONING_EFFORT = os.getenv("OPENAI_REASONING_EFFORT", "low")
REPLY_DECISION_GEMINI_MODEL_NAME = os.getenv("REPLY_DECISION_GEMINI_MODEL_NAME", "")
REPLY_DECISION_OPENAI_MODEL_NAME = os.getenv("REPLY_DECISION_OPENAI_MODEL_NAME", "")

# Порожнє значення — основна модель OpenAI. Окремий жорсткий дефолт тут уже
# раз підвів: gpt-5 вимкнули 11.12.2026, і профілі тихо перестали оновлюватись.
TRAITS_MODEL_NAME = os.getenv("TRAITS_LLM_MODEL", "")

# Модель для етапу збору фактів. Вона працює без персони й лише вирішує, які
# інструменти покликати, тож тут доречна дешевша й швидша модель, ніж для
# фінальної репліки. Порожнє значення — брати основну модель чату.
AGENT_OPENAI_MODEL_NAME = os.getenv("AGENT_OPENAI_MODEL_NAME", "")
AGENT_GEMINI_MODEL_NAME = os.getenv("AGENT_GEMINI_MODEL_NAME", "")

# Історія для відповіді: заморожений шматок фону + хвіст нових повідомлень
# (src/panbot/history/manager.py). Заморожене кешується в OpenAI.
HISTORY_FROZEN_TOKENS = int(os.getenv("HISTORY_FROZEN_TOKENS", "16000"))
HISTORY_TAIL_TOKENS = int(os.getenv("HISTORY_TAIL_TOKENS", "6000"))

# Ціни для оцінки вартості в лозі, $ за 1M токенів. Кешоване читання й запис —
# множники від ціни вхідних токенів (gpt-6.2-sol: читання ×0.05, запис ×1.25).
MODEL_PRICES = {
    "gpt-6.2-sol": {"input": 2.0, "output": 10.0, "cache_read": 0.05, "cache_write": 1.25},
    "gpt-6.1-terra": {"input": 1.0, "output": 5.0, "cache_read": 0.05, "cache_write": 1.25},
}

# Моделі, що приймають явні точки кешу (prompt_cache_breakpoint). Іншим
# шлемо звичайний запит — вони відхилили б його з 400.
EXPLICIT_CACHE_MODELS = {
    m.strip() for m in os.getenv("EXPLICIT_CACHE_MODELS", "gpt-6.2-sol,gpt-6.1-terra").split(",") if m.strip()
}

# Призначення, де автоматичний кеш лишаємо: агент робить кілька кроків з тим
# самим початком, і наступний крок читає попередній з кешу. Решті одиночних
# викликів запис у кеш лише додає 25% до ціни входу.
CACHE_WRITE_PURPOSES = {
    p.strip() for p in os.getenv("CACHE_WRITE_PURPOSES", "agent").split(",") if p.strip()
}

# OpenAI Decisions API (gpt-6-luna): дешеві й швидкі рішення-фільтри —
# чи кликати агента, чи спрацювало правило, чи просять змінити картинку.
DECISIONS_MODEL = os.getenv("DECISIONS_MODEL", "gpt-6-luna")
DECISIONS_TIMEOUT = float(os.getenv("DECISIONS_TIMEOUT", "5"))
# Агента кличемо, якщо ймовірність «потрібні інструменти» не нижча за поріг.
# Поріг навмисно низький: зайвий виклик агента коштує центи, а пропущений —
# відповідь без свіжих даних.
AGENT_GATE_THRESHOLD = float(os.getenv("AGENT_GATE_THRESHOLD", "0.25"))
# Правило спрацьовує, якщо його ймовірність не нижча за поріг (підібрано на
# реальних повідомленнях чату, див. src/rules/matcher.py).
RULES_MIN_PROBABILITY = float(os.getenv("RULES_MIN_PROBABILITY", "0.35"))
EDIT_MIN_PROBABILITY = float(os.getenv("EDIT_MIN_PROBABILITY", "0.5"))
DRAW_MIN_PROBABILITY = float(os.getenv("DRAW_MIN_PROBABILITY", "0.5"))
REPLY_MIN_PROBABILITY = float(os.getenv("REPLY_MIN_PROBABILITY", "0.4"))

# Банка на баяни (src/banka). Пороги підібрано на тижні реальних новин чату
# (22–28.12.2026): косинус лише підбирає кандидатів, банку вирішує Decisions.
BANKA_JAR_URL = "https://send.monobank.ua/jar/6BjaNq1d5B"
BANKA_WINDOW_HOURS = int(os.getenv("BANKA_WINDOW_HOURS", "72"))
BANKA_EMBED_MODEL = os.getenv("BANKA_EMBED_MODEL", "text-embedding-3-small")
BANKA_NEWS_MIN_PROBABILITY = float(os.getenv("BANKA_NEWS_MIN_PROBABILITY", "0.4"))
# Повтори, переказані іншими словами чи мовою, мають косинус 0.6–0.77 — як і
# різні новини на ту саму тему. Тож нижче «майже дослівно» вирішує суддя.
BANKA_COS_CANDIDATE = float(os.getenv("BANKA_COS_CANDIDATE", "0.55"))
BANKA_COS_NEAR_IDENTICAL = float(os.getenv("BANKA_COS_NEAR_IDENTICAL", "0.93"))
BANKA_DUP_MIN_PROBABILITY = float(os.getenv("BANKA_DUP_MIN_PROBABILITY", "0.8"))
# «Чи дізнається читач оригіналу щось важливе нове?» — повтори не вище 0.51,
# оновлення ситуації не нижче 0.92.
BANKA_NEW_INFO_MAX_PROBABILITY = float(os.getenv("BANKA_NEW_INFO_MAX_PROBABILITY", "0.7"))
# Схожі картинки: хеш відбирає кандидатів, Decisions порівнює самі картинки.
BANKA_IMAGE_HASH_DISTANCE = int(os.getenv("BANKA_IMAGE_HASH_DISTANCE", "10"))
# Ближче за це — та сама картинка без Decisions. Різні картинки в чаті
# відрізняються від найближчої на 18+ біт, а перезбережений мем 29.12 мав 3 біти
# і p(та сама)=0.55: на `detail=low` дрібна копія збиває модель.
BANKA_IMAGE_SURE_DISTANCE = int(os.getenv("BANKA_IMAGE_SURE_DISTANCE", "4"))
BANKA_IMAGE_LOOKBACK_DAYS = int(os.getenv("BANKA_IMAGE_LOOKBACK_DAYS", "30"))
BANKA_IMAGE_SAME_MIN_PROBABILITY = float(os.getenv("BANKA_IMAGE_SAME_MIN_PROBABILITY", "0.8"))
# Відповідати на схожі (не байт-у-байт) картинки; false — лише лог.
BANKA_IMAGE_NEAR_REPLY = os.getenv("BANKA_IMAGE_NEAR_REPLY", "true").lower() in ("1", "true", "yes")

# Правила автономних реакцій: фільтр біжить на багатьох повідомленнях, тож
# потрібна швидка й дешева модель, а не основна.
RULES_OPENAI_MODEL_NAME = os.getenv("RULES_OPENAI_MODEL_NAME", "gpt-5.4-nano")
RULES_GEMINI_MODEL_NAME = os.getenv("RULES_GEMINI_MODEL_NAME", "gemini-3.5-flash-lite")
RULES_REASONING_EFFORT = os.getenv("RULES_REASONING_EFFORT", "low")
RULE_COOLDOWN_SECONDS = int(os.getenv("RULE_COOLDOWN_SECONDS", "3600"))
RULE_DAILY_LIMIT = int(os.getenv("RULE_DAILY_LIMIT", "5"))
# Аварійна стеля викликів дешевої моделі на чат за день. У найгіршому випадку
# (правило «на будь-кого») це ≈ кількість повідомлень: медіана ~1050, пік ~1700.
RULES_MAX_CHECKS_PER_DAY = int(os.getenv("RULES_MAX_CHECKS_PER_DAY", "2000"))

# Голосові й кружечки розбирає Gemini незалежно від провайдера чату: він бере
# OGG і MP4 як є і, на відміну від Whisper, чує не лише мову, а й хропіння.
# Порожнє значення — основна модель Gemini.
VOICE_GEMINI_MODEL_NAME = os.getenv("VOICE_GEMINI_MODEL_NAME", "")
# Довші голосові не розшифровуємо: це вже подкаст, а не репліка.
VOICE_MAX_SECONDS = int(os.getenv("VOICE_MAX_SECONDS", "300"))
# Скільки голосових на людину на добу бот розшифровує в кожному чаті.
VOICE_DAILY_LIMIT = int(os.getenv("VOICE_DAILY_LIMIT", "5"))

# Звідки брати картинки для реакцій. Самі картинки в репозиторій не
# потрапляють (.gitignore): локально вони лежать у assets/reactions/, а в
# проді — на томі Fly, змонтованому в /app/data (див. fly.toml).
REACTIONS_DIR = os.getenv(
    "REACTIONS_DIR",
    os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                 "assets", "reactions"),
)

# Повітряна тривога. Джерела:
#   jaam         — jaam.net.ua, токен не потрібен. Сам опитує офіційний
#                  ukrainealarm.com кожні 3 с. Ліміти не задокументовані,
#                  перед сервером Cloudflare, тож опитуємо не частіше 10 с.
#   alerts_in_ua — alerts.in.ua, токен за заявкою на alerts.in.ua/api-request.
#                  Ліміт: мʼякий 8-10 запитів на хвилину, жорсткий 12.
ALERTS_SOURCE = os.getenv("ALERTS_SOURCE", "jaam").strip().lower()
ALERTS_API_TOKEN = os.getenv("ALERTS_API_TOKEN", "")
# Ключ регіону в JAAM — його назва: «м. Київ» (місто), «Київська область».
# Увага: у JAAM є ще ключ «Київ», але він порожній і тривог не показує ніколи.
# «м. Київ» натомість зʼявляється у відповіді лише під час тривоги.
ALERTS_JAAM_REGION = os.getenv("ALERTS_JAAM_REGION", "м. Київ")
# UID регіону в alerts.in.ua: 31 — м. Київ, 14 — Київська область.
ALERTS_REGION_UID = int(os.getenv("ALERTS_REGION_UID", "31"))
ALERTS_REGION_NAME = os.getenv("ALERTS_REGION_NAME", "м. Київ")
# Частіше за ці межі не опитуємо: систематичне перевищення — бан IP.
_ALERTS_MIN_POLL = {"jaam": 10, "alerts_in_ua": 8}.get(ALERTS_SOURCE, 10)
ALERTS_POLL_SECONDS = max(
    _ALERTS_MIN_POLL, int(os.getenv("ALERTS_POLL_SECONDS", str(_ALERTS_MIN_POLL)))
)
_alerts_env = os.getenv("ALERTS_CHAT_IDS")
ALERTS_CHAT_IDS = set()
if _alerts_env:
    ALERTS_CHAT_IDS = {int(x.strip()) for x in _alerts_env.split(",") if x.strip()}

# Стеля викликів інструментів на один хід. Захист від зациклення агента.
AGENT_MAX_STEPS = int(os.getenv("AGENT_MAX_STEPS", "5"))

# Пошук в інтернеті через вбудований інструмент провайдера. Поки що працює
# лише для OpenAI: у Gemini це окремий механізм (google_search grounding).
AGENT_WEB_SEARCH = os.getenv("AGENT_WEB_SEARCH", "true").lower() == "true"

# Профіль користувача оновлюється не частіше, ніж раз на стільки днів.
# Джоб ходить щодня, але бере лише тих, у кого профіль застарів, — так
# навантаження розмазується, а не падає одним місячним піком.
TRAITS_REFRESH_DAYS = int(os.getenv("TRAITS_REFRESH_DAYS", "30"))
TRAITS_REFRESH_BATCH = int(os.getenv("TRAITS_REFRESH_BATCH", "50"))
TRAITS_REFRESH_CONCURRENCY = int(os.getenv("TRAITS_REFRESH_CONCURRENCY", "3"))

# Bot's special user ID for identifying bot messages
BOT_USER_ID = -1  # Special ID for bot messages
MESSAGES_PER_USER = 10

# Configuration for Gemini-enabled chat IDs
_gemini_env = os.getenv("GEMINI_CHAT_IDS")
GEMINI_CHAT_IDS = set()
if _gemini_env:
    GEMINI_CHAT_IDS = {int(x.strip()) for x in _gemini_env.split(",") if x.strip()}

# Configuration for OpenAI-enabled chat IDs
_openai_env = os.getenv("OPENAI_CHAT_IDS")
OPENAI_CHAT_IDS = set()
if _openai_env:
    OPENAI_CHAT_IDS = {int(x.strip()) for x in _openai_env.split(",") if x.strip()}


# Configuration for PanBot-enabled chat IDs (sarcastic bot responses)
_panbot_env = os.getenv("PANBOT_CHAT_IDS")
PANBOT_CHAT_IDS = set()
if _panbot_env:
    PANBOT_CHAT_IDS = {int(x.strip()) for x in _panbot_env.split(",") if x.strip()}

# Чати, де відповідь іде через агента з інструментами. Підмножина PANBOT_CHAT_IDS:
# дозволяє викотити агента на один чат і порівняти з рештою наживо.
_agent_env = os.getenv("AGENT_CHAT_IDS")
AGENT_CHAT_IDS = set()
if _agent_env:
    AGENT_CHAT_IDS = {int(x.strip()) for x in _agent_env.split(",") if x.strip()}

# Чати, де бот розшифровує голосові й кружечки. Порожньо — вимкнено: спершу
# вмикаємо на тестовому чаті й перевіряємо розпізнавання на справжніх записах,
# потім на решті. VOICE_DAILY_LIMIT=0 вимикачем не є: тоді бот на перше голосове
# людини за день відповідає попередженням про ліміт.
_voice_env = os.getenv("VOICE_CHAT_IDS")
VOICE_CHAT_IDS = set()
if _voice_env:
    VOICE_CHAT_IDS = {int(x.strip()) for x in _voice_env.split(",") if x.strip()}


# «Ботяндра, намалюй…». Порожньо — вимкнено. Картинка high 1024×1024 у
# gpt-image-2.6-flare коштує ~$0.053 (+ ~$0.002 на текстовий запит), тож
# стеля на чат 15/день обмежує місяць ~$25.
_image_env = os.getenv("IMAGE_CHAT_IDS")
IMAGE_CHAT_IDS = set()
if _image_env:
    IMAGE_CHAT_IDS = {int(x.strip()) for x in _image_env.split(",") if x.strip()}
IMAGE_MODEL_NAME = os.getenv("IMAGE_MODEL_NAME", "gpt-image-2.6-flare")
IMAGE_QUALITY = os.getenv("IMAGE_QUALITY", "high")
IMAGE_SIZE = os.getenv("IMAGE_SIZE", "1024x1024")
IMAGE_DAILY_LIMIT = int(os.getenv("IMAGE_DAILY_LIMIT", "2"))            # на людину в чаті
IMAGE_CHAT_DAILY_LIMIT = int(os.getenv("IMAGE_CHAT_DAILY_LIMIT", "2"))   # на весь чат
# Карикатура найцікавішої теми дня в «Підсумках дня» (лише в IMAGE_CHAT_IDS), ~$0.12 на день.
DAILY_CARTOON = os.getenv("DAILY_CARTOON", "true").lower() in ("1", "true", "yes")


# Люди, для яких «save» спрацьовує лише з фіксованою імовірністю (46%).
# ID — лише в секреті на Fly.
_save_lottery_env = os.getenv("SAVE_LOTTERY_USER_IDS")
SAVE_LOTTERY_USER_IDS = set()
if _save_lottery_env:
    SAVE_LOTTERY_USER_IDS = {int(x.strip()) for x in _save_lottery_env.split(",") if x.strip()}

# Чати, налаштовані на AI-підсумки (мають конкретного провайдера).
ALLOWED_CHAT_IDS = GEMINI_CHAT_IDS | OPENAI_CHAT_IDS

# Чати, в яких бот працює взагалі: зберігає повідомлення й може відповідати.
# Ширше за ALLOWED_CHAT_IDS, бо чат може мати лише PanBot без щоденних підсумків.
# Раніше on_message гейтився на ALLOWED_CHAT_IDS, тому чат, вказаний тільки в
# PANBOT_CHAT_IDS, не отримував відповідей і не мав історії для контексту.
KNOWN_CHAT_IDS = ALLOWED_CHAT_IDS | PANBOT_CHAT_IDS

KYIV = ZoneInfo(TZ)
DATABASE_URL = os.getenv("DATABASE_URL")
DB_RETENTION_DAYS = int(os.getenv("DB_RETENTION_DAYS", "30"))
LANGCHAIN_DEBUG = os.getenv("LANGCHAIN_DEBUG", "false").lower() == "true"
LOG_FILENAME = os.getenv("LOG_FILENAME", "bot.log")

# LOG_FILENAME = 'bot.log'

logger.remove()
logger.add(
    LOG_FILENAME,
    level="INFO",
    rotation="00:00",
    retention=7,
    encoding='utf-8',
    format=(
        "<green>[{time:YYYY-MM-DD HH:mm:ss}]</green> "
        "<level>{level: <8}</level> "
        "<cyan>{name}:{function}:{line}</cyan>: "
        "<level>{message}</level>"
    ),
    enqueue=True,
    # diagnose друкує значення змінних у трейсбеку, а серед них Application,
    # чий repr містить токен бота. Так токен і потрапив у логи Fly.
    diagnose=False,
)

# Also duplicate logs to stderr/console, not only file
logger.add(
    lambda msg: print(msg, end=''),  # just use print (or sys.stderr as needed)
    level="INFO",
    format=(
        "<green>[{time:YYYY-MM-DD HH:mm:ss}]</green> "
        "<level>{level: <8}</level> "
        "<cyan>{name}:{function}:{line}</cyan>: "
        "<level>{message}</level>"
    ),
    enqueue=True,
    # diagnose друкує значення змінних у трейсбеку, а серед них Application,
    # чий repr містить токен бота. Так токен і потрапив у логи Fly.
    diagnose=False,
)

class InterceptHandler(logging.Handler):
    def emit(self, record):
        try:
            level = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno
        logger.opt(exception=record.exc_info).log(
            level, record.getMessage()
        )

logging.basicConfig(handlers=[InterceptHandler()], level=logging.NOTSET, force=True)
logging.captureWarnings(True)

class InfoFilter(logging.Filter):
    def filter(self, record):
        return record.levelno != logging.INFO


httpx_logger = logging.getLogger("httpx")
httpx_logger.addFilter(InfoFilter())

log = logger


def _mask_password(url: str | None) -> str | None:
    """postgres://user:secret@host/db -> postgres://user:***@host/db.

    Без маски пароль від бази потрапляв у логи Fly на кожному старті.
    """
    if not url:
        return url
    parts = urlsplit(url)
    if not parts.password:
        return url
    netloc = parts.netloc.replace(f":{parts.password}@", ":***@", 1)
    return urlunsplit(parts._replace(netloc=netloc))

log.info("Configuration loaded.")
log.info(f"TZ={TZ}")
log.info(f"GEMINI_CHAT_IDS={GEMINI_CHAT_IDS}")
log.info(f"OPENAI_CHAT_IDS={OPENAI_CHAT_IDS}")
log.info(f"ALLOWED_CHAT_IDS={ALLOWED_CHAT_IDS}")
log.info(f"KNOWN_CHAT_IDS={KNOWN_CHAT_IDS}")
log.info(f"DATABASE_URL={_mask_password(DATABASE_URL)}")
log.info(f"GEMINI_MODEL_NAME={GEMINI_MODEL_NAME}")
log.info(f"OPENAI_MODEL_NAME={OPENAI_MODEL_NAME}, effort={OPENAI_REASONING_EFFORT or 'default'}")
log.info(f"TRAITS_MODEL_NAME={TRAITS_MODEL_NAME or OPENAI_MODEL_NAME}")
log.info(f"REPLY_DECISION_GEMINI_MODEL_NAME={REPLY_DECISION_GEMINI_MODEL_NAME}")
log.info(f"REPLY_DECISION_OPENAI_MODEL_NAME={REPLY_DECISION_OPENAI_MODEL_NAME}")
log.info(f"PANBOT_CHAT_IDS={PANBOT_CHAT_IDS}")
log.info(f"AGENT_CHAT_IDS={AGENT_CHAT_IDS}")
log.info(f"AGENT_OPENAI_MODEL_NAME={AGENT_OPENAI_MODEL_NAME}")
log.info(f"AGENT_GEMINI_MODEL_NAME={AGENT_GEMINI_MODEL_NAME}")
log.info(f"AGENT_MAX_STEPS={AGENT_MAX_STEPS}")
log.info(
    f"DECISIONS: model={DECISIONS_MODEL}, agent_gate>={AGENT_GATE_THRESHOLD}, "
    f"rules>={RULES_MIN_PROBABILITY}, edit>={EDIT_MIN_PROBABILITY}, draw>={DRAW_MIN_PROBABILITY}, reply>={REPLY_MIN_PROBABILITY}"
)
log.info(
    f"BANKA: window={BANKA_WINDOW_HOURS}h, embed={BANKA_EMBED_MODEL}, news>={BANKA_NEWS_MIN_PROBABILITY}, "
    f"cos {BANKA_COS_CANDIDATE}/{BANKA_COS_NEAR_IDENTICAL}, dup>={BANKA_DUP_MIN_PROBABILITY}, "
    f"new_info<{BANKA_NEW_INFO_MAX_PROBABILITY}, image hash<={BANKA_IMAGE_HASH_DISTANCE} (sure<={BANKA_IMAGE_SURE_DISTANCE}), "
    f"image near reply={'on' if BANKA_IMAGE_NEAR_REPLY else 'log only'}"
)
log.info(
    f"RULES: openai={RULES_OPENAI_MODEL_NAME}, gemini={RULES_GEMINI_MODEL_NAME}, "
    f"effort={RULES_REASONING_EFFORT}, cooldown={RULE_COOLDOWN_SECONDS}s, "
    f"daily_limit={RULE_DAILY_LIMIT}, max_checks/day={RULES_MAX_CHECKS_PER_DAY}"
)
log.info(f"AGENT_WEB_SEARCH={AGENT_WEB_SEARCH}")
log.info(f"REACTIONS_DIR={REACTIONS_DIR}")
log.info(f"ALERTS_SOURCE={ALERTS_SOURCE}")
log.info(f"ALERTS_API_TOKEN={'set' if ALERTS_API_TOKEN else 'not set'}")
log.info(f"ALERTS_JAAM_REGION={ALERTS_JAAM_REGION}")
log.info(f"ALERTS_REGION_UID={ALERTS_REGION_UID} ({ALERTS_REGION_NAME})")
log.info(f"ALERTS_POLL_SECONDS={ALERTS_POLL_SECONDS}")
log.info(f"ALERTS_CHAT_IDS={ALERTS_CHAT_IDS}")
# Самі ID не друкуємо — лише скільки людей у лотереї.
log.info(f"SAVE_LOTTERY_USER_IDS: {len(SAVE_LOTTERY_USER_IDS)} людей")
log.info(f"MESSAGES_PER_USER={MESSAGES_PER_USER}")
log.info(f"VOICE_CHAT_IDS={VOICE_CHAT_IDS}")
log.info(f"VOICE_GEMINI_MODEL_NAME={VOICE_GEMINI_MODEL_NAME}")
log.info(f"VOICE_MAX_SECONDS={VOICE_MAX_SECONDS}")
log.info(f"VOICE_DAILY_LIMIT={VOICE_DAILY_LIMIT}")
log.info(
    f"IMAGE: chats={IMAGE_CHAT_IDS}, model={IMAGE_MODEL_NAME}, quality={IMAGE_QUALITY}, "
    f"size={IMAGE_SIZE}, limits={IMAGE_DAILY_LIMIT}/людину, {IMAGE_CHAT_DAILY_LIMIT}/чат, "
    f"daily_cartoon={'on' if DAILY_CARTOON else 'off'}"
)
