from langchain_core.chat_history import BaseChatMessageHistory
from langchain_core.messages import BaseMessage, HumanMessage, AIMessage
import tiktoken
from datetime import datetime, timezone, timedelta
from src.tools.db import db
import src.tools.config as config

try:
    _encoder = tiktoken.encoding_for_model(config.OPENAI_MODEL_NAME)
except KeyError:
    _encoder = tiktoken.get_encoding("cl100k_base")

# Скільки токенів фону заморожуємо одним шматком і скільки нових повідомлень
# допускаємо хвостом після нього, перш ніж заморозити заново. Разом — 16–22k,
# як і колишні «останні 20k». Див. HistoryWindow.
FROZEN_TOKENS = config.HISTORY_FROZEN_TOKENS
TAIL_TOKENS = config.HISTORY_TAIL_TOKENS

# chat_id → (message_id першого, message_id останнього) замороженого повідомлення.
# У пам'яті: після рестарту просто заморозиться заново — один промах кешу.
_frozen: dict[int, tuple[int, int]] = {}


class HistoryWindow(list):
    """Історія як звичайний список повідомлень + межа замороженої частини.

    Кеш OpenAI працює лише на незмінному початку запиту. Якщо щоразу брати
    «останні 20k токенів», початок зсувається з кожним новим повідомленням
    у чаті — і кешувати нічого. Тому фон заморожується шматком: перші
    frozen_count повідомлень лишаються тими самими, поки хвіст нових не
    переросте TAIL_TOKENS. Тоді шматок заморожується заново.

    Заморожена частина завжди закінчується повідомленням людини: точку кешу
    OpenAI приймає лише в її повідомленні, а не в репліці бота.
    """

    def __init__(self, messages=(), frozen_count: int = 0):
        super().__init__(messages)
        self.frozen_count = frozen_count

    @property
    def frozen(self) -> list[BaseMessage]:
        return list(self[: self.frozen_count])

    @property
    def tail(self) -> list[BaseMessage]:
        return list(self[self.frozen_count :])


def _to_message(row) -> BaseMessage | None:
    text = (row["text"] or "").strip()
    if not text:
        return None
    if row["user_id"] == config.BOT_USER_ID:
        return AIMessage(content=text)
    name = row["full_name"] or row["username"] or "Учасник"
    return HumanMessage(content=f"{name}: {text}")


def _tokens(message: BaseMessage) -> int:
    return len(_encoder.encode(message.content))


class ChatContextHistory(BaseChatMessageHistory):
    """
    Історія повідомлень, яка поєднує:
    1. Останні повідомлення чату (загальний контекст).
    2. Історію безпосереднього діалогу з ботом (якщо є).
    """

    def __init__(self, chat_id: int, current_message_id: int, reply_to_id: int = None, max_tokens: int = 20000):
        self.chat_id = chat_id
        self.current_message_id = current_message_id
        self.reply_to_id = reply_to_id
        self.max_tokens = max_tokens
        self._messages = []

    @property
    def messages(self) -> HistoryWindow:
        # Ланцюжок реплаїв тягнемо першим і БЕЗ часових меж: коли користувач явно
        # відповідає на повідомлення, він хоче говорити саме про нього, скільки б
        # днів тому воно не було. Вікно обмежує лише загальний фон чату.
        thread_rows = self._fetch_thread_rows()
        if thread_rows:
            # Тред короткий (до 25 повідомлень) і в кожного свій — не заморожуємо.
            return HistoryWindow(self._budgeted(thread_rows))

        # Загальний фон беремо тільки тоді, коли треду немає.
        now = datetime.now(timezone.utc)
        start_time = int((now - timedelta(hours=48)).timestamp())
        end_time = int(now.timestamp())
        rows = self._fetch_messages(start_time, end_time)
        if not rows:
            return HistoryWindow()
        return self._frozen_window(rows)

    def _budgeted(self, rows_newest_first: list[dict]) -> list[BaseMessage]:
        """Найновіші повідомлення в межах max_tokens, від старих до нових."""
        messages = []
        used_tokens = 0
        for row in rows_newest_first:
            msg = _to_message(row)
            if msg is None:
                continue
            tokens = _tokens(msg)
            if used_tokens + tokens > self.max_tokens:
                break
            messages.append((row["ts_utc"], msg))
            used_tokens += tokens
        messages.sort(key=lambda item: item[0])
        return [msg for _, msg in messages]

    def _frozen_window(self, rows_newest_first: list[dict]) -> HistoryWindow:
        rows = list(reversed(rows_newest_first))  # від старих до нових
        position = {row["message_id"]: i for i, row in enumerate(rows)}

        state = _frozen.get(self.chat_id)
        if state and state[0] in position and state[1] in position and position[state[0]] <= position[state[1]]:
            start, end = position[state[0]], position[state[1]]
            tail = [m for m in map(_to_message, rows[end + 1 :]) if m is not None]
            if sum(map(_tokens, tail)) <= TAIL_TOKENS:
                frozen = [m for m in map(_to_message, rows[start : end + 1]) if m is not None]
                return HistoryWindow(frozen + tail, frozen_count=len(frozen))

        return self._refreeze(rows)

    def _refreeze(self, rows: list[dict]) -> HistoryWindow:
        """Новий заморожений шматок: від найновішого повідомлення людини назад на FROZEN_TOKENS."""
        end = next(
            (i for i in range(len(rows) - 1, -1, -1)
             if rows[i]["user_id"] != config.BOT_USER_ID and _to_message(rows[i]) is not None),
            None,
        )
        if end is None:
            return HistoryWindow(self._budgeted(list(reversed(rows))))

        frozen: list[BaseMessage] = []
        used = 0
        start = end
        for i in range(end, -1, -1):
            msg = _to_message(rows[i])
            if msg is None:
                continue
            tokens = _tokens(msg)
            if used + tokens > FROZEN_TOKENS:
                break
            frozen.append(msg)
            used += tokens
            start = i
        frozen.reverse()
        tail = [m for m in map(_to_message, rows[end + 1 :]) if m is not None]
        _frozen[self.chat_id] = (rows[start]["message_id"], rows[end]["message_id"])
        return HistoryWindow(frozen + tail, frozen_count=len(frozen))

    def _fetch_thread_rows(self) -> list[dict]:
        if not self.reply_to_id:
            return []

        # Увесь ланцюжок, а не обрізаний на першому повідомленні бота. Раніше
        # у відповідь на репліку бота модель бачила лише цю репліку: Тамара
        # процитувала вірш, бот відповів, а на «хто автор?» у відповідь на
        # відповідь бота сам вірш до моделі вже не доходив. Довжину обмежують
        # max_depth і бюджет токенів у messages.
        return self._fetch_reply_chain(self.reply_to_id, max_depth=25)

    def _fetch_reply_chain(self, message_id: int, max_depth: int = 25) -> list[dict]:
        """Ланцюжок повідомлень угору за reply_to_message_id.

        Один рекурсивний CTE замість циклу з окремим запитом на кожен крок:
        раніше це було до 25 послідовних звернень до БД на одну відповідь бота,
        кожне зі своїм TCP-з'єднанням.
        """
        try:
            with db() as conn, conn.cursor() as cur:
                cur.execute(
                    """WITH RECURSIVE chain AS (
                           SELECT text, full_name, username, ts_utc, user_id,
                                  message_id, reply_to_message_id, 1 AS depth
                           FROM messages
                           WHERE chat_id = %(chat_id)s AND message_id = %(message_id)s
                           UNION ALL
                           SELECT m.text, m.full_name, m.username, m.ts_utc, m.user_id,
                                  m.message_id, m.reply_to_message_id, c.depth + 1
                           FROM messages m
                           JOIN chain c ON m.message_id = c.reply_to_message_id
                           WHERE m.chat_id = %(chat_id)s AND c.depth < %(max_depth)s
                       )
                       SELECT text, full_name, username, ts_utc, user_id,
                              message_id, reply_to_message_id
                       FROM chain
                       ORDER BY depth""",
                    {
                        "chat_id": self.chat_id,
                        "message_id": message_id,
                        "max_depth": max_depth,
                    },
                )
                return list(cur.fetchall())
        except Exception as e:
            config.log.error(f"Error fetching reply chain from DB: {e}")
            return []

    def _fetch_messages(self, start_ts: int, end_ts: int):
        try:
            with db() as conn, conn.cursor() as cur:
                cur.execute(
                    """SELECT text, full_name, username, ts_utc, user_id, message_id, reply_to_message_id
                       FROM messages
                       WHERE chat_id = %s
                         AND ts_utc >= %s
                         AND ts_utc <= %s
                         AND message_id != %s
                       ORDER BY ts_utc DESC LIMIT 2000""",
                    (self.chat_id, start_ts, end_ts, self.current_message_id)
                )
                return cur.fetchall()
        except Exception as e:
            config.log.error(f"Error fetching history from DB: {e}")
            return []

    def add_message(self, message: BaseMessage) -> None:
        pass

    def clear(self) -> None:
        pass
