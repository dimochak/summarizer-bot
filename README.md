# PanBot — a Telegram bot for group chats

A sarcastic bot for Ukrainian group chats: daily summaries, in-chat replies,
duplicate-image detection and participant profiles. Runs on OpenAI or Gemini —
the provider is configured per chat.

---

## Features

**Daily post.** At 23:59 (Europe/Kyiv) it posts **#Підсумки_дня**: the day's numbers
("Цифри дня") followed by the top posts by reactions (see below), and a pointer to `/summary_last_day`
for the full summary of that day. If there is nothing to show, nothing is posted.
In `IMAGE_CHAT_IDS` the post is a picture: an ironic cartoon of the day's most interesting topic,
with a one-line comment, the numbers and the top in the caption. First the main model reads all
of the day's messages (reply chains and reactions marked), groups them into 3–7 topics and picks
the liveliest one (most people, replies and reactions; never a tragedy); then a short second call
turns that topic, with its details and quotes, into a cartoon for gpt-image. The caption is capped
at 1024 characters, so the bottom lines of the numbers go first when it is long. Chat members are
drawn only as generic characters, never with their faces. ~$0.12 a day; it doesn't use the
"намалюй" limits. If the cartoon fails, the post goes out as text (`src/daily_cartoon/`).

**Цифри дня.** Plain SQL, no model calls, ~0.3 s per chat: message count vs the previous
week's average (and a 30-day record, once there are 14 days of history), the busiest
10 minutes, the chattiest and the wordiest person (one line when it's the same person),
most reactions received, most reactions per post (5+ posts), most reactions given, who
got replies from the most people, the pair who replied to each other most, the largest
reply tree of the day, reposted pictures ("баяни"), and how often the bot was called and
rules fired. Bots, anonymous admins and channel posts are never nominated; names are
plain text, not @mentions, so nobody gets pinged. Quiet days (<30 messages) get no block.
Only in the daily post — `/summary_now` and `/summary_last_day` don't show it (`src/daily_stats/`).

**Topic summary on demand.** `/summary_now` posts the topics discussed today, each
linking to the topic's first message and to its initiator, followed by the top posts.
`/summary_last_day` does the same for the day of the latest daily post: yesterday, or
today between 23:59 and midnight, so tapping it right under the post works.
Tone is controlled by a toxicity level of 0–9 (`/summary_now 3`). If the model's safety
filter blocks the request, the bot automatically retries at a lower level, down to 0.

**In-chat replies (PanBot).** Responds only when explicitly called: direct address
(`ботяндра`, `ботяндрік`, `пан бот`) or a reply to one of its own messages. Phrases
like "що скажеш" between other people don't trigger it. Whether to actually reply
is decided cheaply: a message that starts by addressing the bot ("ботяндра, …") always gets
a reply; anything else (a reply to the bot, a mention mid-sentence) goes to the Decisions API
(`REPLY_MIN_PROBABILITY`). When it decides not to, the bot silently puts a
👍 or 🤡 reaction on the message instead of writing anything. Asked "what can you do?",
it lists only the features enabled in that chat (built from config in
`src/panbot/capabilities.py` — add a line there when adding a feature). Context is assembled from the reply thread
rather than the whole chat. Daily limit: 10 requests per user.
Before the tool agent (web search, weather, chat history), the Decisions API decides in
~0.2–0.9 s whether tools are needed at all; on a week of real calls the agent was skipped
for ~2/3 of them (`AGENT_GATE_THRESHOLD`). If the Decisions API fails, the agent runs as before.
The reply request is built for OpenAI prompt caching: the fixed part (persona, rules,
capabilities) comes first, then chat history, then everything specific to this message
(profile, quote, facts, rule, creator flag). History background is frozen in a ~16k-token
chunk that stays unchanged until ~6k tokens of newer messages pile up after it, so
consecutive replies read it from cache at 5% of the input price. On real calls this cut
the reply cost by ~60%. Each reply logs its tokens and cost:
`PanBotEngine gpt-6.2-sol: in 15382 (кеш: читання 14537, запис 0), out 42, ≈$0.0033`.

**Банка on reposts (баяни).** In PanBot chats every post is checked in the background
(`src/banka/`), one at a time per chat, so two people forwarding the same news seconds apart
are still caught. On a repost the bot replies with a sarcastic comment linking the original and
the donation jar, written by the main model **without chat history** (persona, author profile
and the link are enough: ~$0.006 per reply instead of ~$0.04). Your own repost is never a банка,
and neither is a reply to the original.
- *Pictures*: the same file (`file_unique_id`) → банка. A resaved, compressed or slightly
  cropped copy is found by a 64-bit dHash. Up to 4 differing bits it is the same picture
  outright (different pictures in the chat are 18+ bits apart); 5–10 bits go to the Decisions API,
  which compares the two pictures. `BANKA_IMAGE_NEAR_REPLY=false` turns these replies into log lines.
- *News*: cheap pre-filter (forward from a channel, a link, a caption, plain text of 80+ chars) →
  Decisions "news or chatter?" (channel forwards skip it) → embedding of the text without links →
  the original among other people's news of the last 72 h: same link; same video preview or
  near-identical text; otherwise up to 5 nearest by cosine go to a Decisions judge. Cosine alone
  can't decide: on a week of real news, paraphrased repeats scored 0.6–0.77, same as different
  news on the same topic. The judge sees the post type (`[відео]`/`[фото]`/`[текст]`): a video of
  an event after a text news item is new material. A last question — "would someone who read the
  original learn something important?" — keeps updates (the bridge now closed in both directions,
  confirmed numbers) from being called reposts. On 22–28.12 it found 8 reposts.
  Cost: ~$0.3–0.5/month for detection plus ~$0.006 per reply.

**Pictures.** Call the bot in a reply to a photo, or in the photo's own caption
("ботяндра, що тут написано?"), and it sees the picture: reads text from screenshots,
describes what's on it, judges memes. The image goes both to the fact-gathering agent
(so it can look up what's in it) and to the final reply. Photos and image documents
(JPEG, PNG, WebP, GIF up to 10 MB) are supported; videos, GIFs-as-animations and
stickers are not. Photo captions are now stored in history as `[🖼 фото] <caption>`,
so they show up in summaries and the bot's context (`src/panbot/vision.py`).

**Autonomous rules.** The creator can teach the bot when to step in on its own, right
from the chat: `ботяндра, нове правило: троль Женю і Дашу, коли вони згадують про зайку`.
The main model turns the text into a condition, the people whose messages trigger it
(matched to user_ids among the chat's participants; an unknown name rejects the rule)
and an action — a reply in the bot's voice or just an emoji reaction. `ботяндра, правила`
lists them, `ботяндра, видали правило 3` removes one. Only the creator can manage rules.

Every other message goes through a cheap ladder: no LLM at all unless some rule could
apply (author matches, not on cooldown, under the daily limit); then the OpenAI Decisions API
(`gpt-6-luna`, probabilities instead of text, ~0.2 s) picks the most likely rule, which fires
at probability ≥ 0.35 (tuned on 250 real chat messages); only then the regular bot replies.
Parsing a new rule still uses `RULES_*_MODEL_NAME`. Each rule fires at
most once an hour and 5 times a day; a per-chat ceiling caps cheap-model calls per day
(`src/rules/`). Explicit calls never go through rules.

**On-demand summaries.** In chat: "підсумуй останні 100 повідомлень",
"що було за 5 годин", "що відбулось за 30 хв".

**Top posts by reactions.** The day's five most reacted-to posts (text, photos, videos,
GIFs…) with links: the whole daily post, and the end of `/summary_now`. A person counts once however many
reactions they leave, and reacting to your own post doesn't count. The bot must be an
**admin** in the chat, otherwise Telegram doesn't send it reactions; it warns about
that in the log on startup. Only reactions made after the feature went live are counted.

**Save to private chat.** Reply `save` to a picture, GIF or video in the chat and the
bot sends a copy to your private chat with it. Telegram doesn't let bots write first,
so you need to press Start in the bot's private chat once; if you haven't, the bot
replies with a one-tap link. Success is shown as a 👍 reaction, not a chat message.
For people listed in `SAVE_LOTTERY_USER_IDS`, `save` works only 46% of the time; a miss
gets a mocking reply that tells them so. Posts by anonymous admins can't be saved.

**Duplicate image detection.** If a picture was already posted in this chat, the bot
points that out with a link to the original.

**Air raid alerts.** The bot posts a GIF when an air raid alert starts in the configured
region and another one when it ends. Data comes from [JAAM](https://jaam.net.ua/api)
(no token needed; it mirrors the official ukrainealarm.com feed) or from alerts.in.ua.
GIFs live outside the repo, see `assets/reactions/README.md`. This is chat fun, not a
warning system: use the official alert app for that.

**Voice messages and video notes.** In chats listed in `VOICE_CHAT_IDS` (none by
default), the bot transcribes voice messages and round video notes with Gemini and
replies with a toxic remark plus the transcript ("Невже так складно писати буквами?").
A snoring-only recording gets a "прокидайся" instead, a recording with no words gets
no reply at all (it is still stored in history), and forwarding someone else's
voice message earns its own jab. Limits: 5 transcriptions per person per day and
5 minutes per message. The transcript is stored as the message text, so voice messages
show up in daily summaries and in PanBot's context. Reply phrases live in
`src/voice/templates/*.j2`, so adding one is a one-file edit.

**Participant profiles (traits).** Tone, topics, verbosity and language preferences
feed into the bot's replies. Refreshed automatically every 30 days.

**Custom persona.** The bot's creator can rewrite its persona straight from the chat:
`ботяндра, твоя нова роль <description>`.

---

## Stack

- **Python 3.11+**, **uv** for dependency management
- **python-telegram-bot 21** in long-polling mode, `JobQueue` for scheduled jobs
- **LangChain** — a single client factory (`src/core/llm.py`) for both OpenAI and Gemini
- **PostgreSQL** via psycopg 3 with a connection pool
- **Fly.io** for deployment, **GitHub Actions** for linting, tests and auto-deploy

---

## Commands

| Command | Description |
|---|---|
| `/summary_now [0-9]` | Summary for today; the argument sets the toxicity level (defaults to 9) |
| `/summary_last_day [0-9]` | Summary for the day of the latest daily post (yesterday until 23:59) |
| `/chatid` | Shows the chat_id and which services are enabled for this chat |
| `/enable_summaries` | Enables automatic daily summaries |
| `/disable_summaries` | Disables them |
| `/status_summaries` | Shows the provider and the state of daily summaries |
| `/face_on` | Lets the bot draw **you** with your real face (Telegram avatar); as a reply to your own photo — from that photo. Only for yourself |
| `/face_off` | Withdraws it: you're drawn as a generic character again |
| `/face_status` | Shows whether your face is on |

Faces in drawings: the bot stores only the consent flag (and the Telegram `file_id` if you pointed at
your own photo). The avatar is fetched at drawing time, sent to OpenAI with the request, and not kept.
Who can appear: the requester, the author of the replied message and people mentioned in the request
(`@username` or picked from the list) — never guessed from names. Up to 4 input images per drawing.

---

## Configuration

### Required

```dotenv
TELEGRAM_BOT_TOKEN=123456789:AA...
OPENAI_API_KEY=sk-...
GEMINI_API_KEY=AIza...
DATABASE_URL=postgresql://user:pass@host:5432/dbname
```

### Which chats to serve

Comma-separated chat IDs. A chat may appear in several lists at once.

```dotenv
# Summary provider — decides whose model serves the chat
OPENAI_CHAT_IDS=-1001234567890
GEMINI_CHAT_IDS=-1001111111111

# Where the bot replies in chat
PANBOT_CHAT_IDS=-1001234567890
```

A chat may be listed in `PANBOT_CHAT_IDS` **only** — the bot will reply there but
will not produce daily summaries.

### Optional

```dotenv
TZ=Europe/Kyiv

# Models
OPENAI_MODEL_NAME=gpt-6.2-sol
OPENAI_REASONING_EFFORT=low  # all OpenAI calls except rules; empty — model default (gpt-6.2-sol rejects "none")
EXPLICIT_CACHE_MODELS=gpt-6.2-sol,gpt-6.1-terra  # models that accept explicit cache breakpoints
HISTORY_FROZEN_TOKENS=16000  # frozen (cached) chunk of chat background
HISTORY_TAIL_TOKENS=6000     # newer messages after it before re-freezing
CACHE_WRITE_PURPOSES=agent   # keep automatic caching only here (multi-step); other calls write nothing
GEMINI_MODEL_NAME=gemini-2.5-flash
# Model for the topic check of picture reactions (src/reactions); "should I reply?" is on Decisions
REPLY_DECISION_OPENAI_MODEL_NAME=
REPLY_DECISION_GEMINI_MODEL_NAME=
TRAITS_LLM_MODEL=            # empty — use OPENAI_MODEL_NAME

# GIF reply when a specific person is tagged: "@username=folder" or "telegram_id=folder"
MENTION_REACTIONS=

# "save" works only 46% of the time for these user IDs
SAVE_LOTTERY_USER_IDS=

# Air raid alerts (off until ALERTS_CHAT_IDS is set)
ALERTS_CHAT_IDS=            # comma-separated chat IDs
ALERTS_SOURCE=jaam          # jaam | alerts_in_ua
ALERTS_JAAM_REGION=м. Київ  # JAAM key: "м. Київ" (city), "Київська область"; not "Київ" (always empty)
ALERTS_API_TOKEN=           # alerts_in_ua only
ALERTS_REGION_UID=31        # alerts_in_ua only: 31 = Kyiv city, 14 = Kyiv oblast
ALERTS_REGION_NAME=м. Київ  # shown in the message
ALERTS_POLL_SECONDS=        # default and minimum: 10 for jaam, 8 for alerts_in_ua

# Voice messages and video notes (always Gemini, whatever the chat's provider)
VOICE_CHAT_IDS=             # where to transcribe; empty — feature off
VOICE_GEMINI_MODEL_NAME=    # empty — use GEMINI_MODEL_NAME
VOICE_MAX_SECONDS=300       # longer ones are not transcribed
VOICE_DAILY_LIMIT=5         # transcriptions per person per chat per day

# "Ботяндра, намалюй…" — image generation (OpenAI gpt-image)
IMAGE_CHAT_IDS=             # where drawing is on; empty — feature off
IMAGE_MODEL_NAME=gpt-image-2.6-flare
IMAGE_QUALITY=high          # ~$0.055 per 1024x1024 image
IMAGE_SIZE=1024x1024
IMAGE_DAILY_LIMIT=2         # images per person per chat per day
IMAGE_CHAT_DAILY_LIMIT=2    # images per chat per day, hard cap (~$0.11/day per chat)
DAILY_CARTOON=true          # cartoon of the day in the daily post (IMAGE_CHAT_IDS only)

# OpenAI Decisions API — cheap filters answered with probabilities (src/core/decisions.py)
DECISIONS_MODEL=gpt-6-luna
DECISIONS_TIMEOUT=5
AGENT_GATE_THRESHOLD=0.25   # call the tool agent only if p(needs tools) >= this
RULES_MIN_PROBABILITY=0.35  # a rule fires at this probability
EDIT_MIN_PROBABILITY=0.5    # "change this picture" without «намалюй»
REPLY_MIN_PROBABILITY=0.4   # reply in text (otherwise a reaction) when not addressed by name
DRAW_MIN_PROBABILITY=0.5    # "draw" asked without the imperative («можеш намалювати…?»)

# Банка on reposts (src/banka)
BANKA_WINDOW_HOURS=72              # look for the original among news of the last N hours
BANKA_EMBED_MODEL=text-embedding-3-small
BANKA_NEWS_MIN_PROBABILITY=0.4     # "news or chatter?"
BANKA_COS_CANDIDATE=0.55           # nearest posts above this go to the judge
BANKA_COS_NEAR_IDENTICAL=0.93      # near-identical text skips the judge
BANKA_DUP_MIN_PROBABILITY=0.8      # judge: same news
BANKA_NEW_INFO_MAX_PROBABILITY=0.7 # ...unless it adds something important
BANKA_IMAGE_HASH_DISTANCE=10       # dHash bits for a picture candidate
BANKA_IMAGE_SURE_DISTANCE=4        # ...this close: same picture without Decisions
BANKA_IMAGE_LOOKBACK_DAYS=30
BANKA_IMAGE_SAME_MIN_PROBABILITY=0.8
BANKA_IMAGE_NEAR_REPLY=true        # resaved pictures: reply (false — log only)

# Autonomous rules (set from the chat by the creator)
RULES_OPENAI_MODEL_NAME=gpt-5.4-nano  # parsing new rules only
RULES_GEMINI_MODEL_NAME=gemini-3.5-flash-lite
RULES_REASONING_EFFORT=low  # OpenAI only; empty — model default
RULE_COOLDOWN_SECONDS=3600  # per rule
RULE_DAILY_LIMIT=5          # fires per rule per day
RULES_MAX_CHECKS_PER_DAY=2000  # cheap-model calls per chat per day, emergency ceiling

# Database
DB_RETENTION_DAYS=30        # old data is purged daily at 04:00
DB_POOL_MAX_SIZE=10

# Participant profiles, refreshed daily at 05:00
TRAITS_REFRESH_DAYS=30      # how often each individual profile is refreshed
TRAITS_REFRESH_BATCH=50     # max profiles per run
TRAITS_REFRESH_CONCURRENCY=3

# Diagnostics
LOG_FILENAME=bot.log
LANGCHAIN_DEBUG=false
```

---

## Running locally

1. Create a bot via [@BotFather](https://t.me/botfather), disable Group Privacy
   (`/setprivacy` → Disable) so the bot can see all chat messages, and add it to a group.

2. Install dependencies and prepare a `.env` following the example above:

```bash
uv sync
```

3. Run it:

```bash
uv run python -m src.main
```

To find a `chat_id`, add the bot to the chat and call `/chatid`. Alternatively, copy a
link to any message in a private supergroup — `https://t.me/c/<id>/<msg>` — and the
`chat_id` is `-100<id>`.

---

## Tests

```bash
uv run pytest
```

Tests need neither a `.env` nor a live database: `tests/conftest.py` supplies default
environment values and blocks any attempt to open a real database connection or call
an LLM.

Integration tests run against a real Postgres and are skipped without one:

```bash
XXL_TEST_DATABASE_URL=postgresql://... uv run pytest -m integration
```

---

## Layout

```
src/
  core/llm.py          # single LLM client factory (provider + model per purpose)
  panbot/              # in-chat replies
    engine/            # response generation and the reply decision
    history/           # context assembly from the reply thread
    prompts/           # prompts as Jinja2 templates
    formatting.py      # coerces LLM output into HTML that Telegram accepts
  summarizer/          # daily summaries
  traits/              # participant profiles
  reactions/           # GIF replies to mentions of chosen subjects
  alerts/              # air raid alert GIFs
  top_posts/           # posts and reactions for the digest's top by reactions
  daily_stats/         # "Цифри дня" block of the daily post
  daily_cartoon/       # cartoon of the day for the daily post
  draw/                # "Ботяндра, намалюй…" — images via gpt-image, own daily limits; faces by /face_on
  save/                # "save" reply -> copy of the picture in your private chat
  banka/               # банка on reposted pictures and news (hash, embeddings, Decisions judge)
  tools/               # config, database, handlers, scheduler
```

---

## Deployment

Pushing to `master` triggers GitHub Actions: linting (ruff) and tests (pytest), and
only once both pass does `flyctl deploy` run. Other branches go through the checks
but are not deployed.

---

## Roadmap

The bot is gradually moving to a tool-calling agent architecture: searching the web
for current information, handling audio and video, and longer-term memory.
The full plan lives in [docs/AGENT_MIGRATION_PLAN.md](docs/AGENT_MIGRATION_PLAN.md).
