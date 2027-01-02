"""Банка на баяни: хеш картинок, відбір новин, пошук оригіналу й обробка поста."""
import io
import math
import random
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest
from PIL import Image, ImageDraw

import src.banka.media as media
import src.banka.news as news
import src.banka.service as service
import src.tools.config as config

CHAT_ID = -100777
NOW = 1_767_000_000


# --- хеш картинок ---

def _picture(seed: int) -> Image.Image:
    rnd = random.Random(seed)
    im = Image.new("RGB", (640, 480), (rnd.randint(0, 255),) * 3)
    draw = ImageDraw.Draw(im)
    for _ in range(15):
        x, y = rnd.randint(0, 580), rnd.randint(0, 420)
        draw.ellipse([x, y, x + rnd.randint(30, 160), y + rnd.randint(30, 160)],
                     fill=tuple(rnd.randint(0, 255) for _ in range(3)))
    return im


def _jpeg(im: Image.Image, quality=85, size=None) -> bytes:
    if size:
        im = im.resize(size)
    out = io.BytesIO()
    im.save(out, "JPEG", quality=quality)
    return out.getvalue()


def test_resaved_picture_keeps_hash():
    original = _picture(1)
    resaved = _jpeg(original.crop((6, 6, 634, 474)), quality=35, size=(320, 240))
    assert media.distance(media.dhash(_jpeg(original)), media.dhash(resaved)) <= 6


def test_different_pictures_differ():
    assert media.distance(media.dhash(_jpeg(_picture(1))), media.dhash(_jpeg(_picture(2)))) > 15


def test_hash_fits_bigint():
    for seed in range(20):
        h = media.dhash(_jpeg(_picture(seed)))
        assert -(1 << 63) <= h < (1 << 63)
    assert media.distance(-1, 0) == 64


# --- відбір без LLM ---

@pytest.mark.parametrize("text, has_media, channel, expected", [
    ("ага, згоден", False, False, False),
    ("це просто довга репліка, але все одно коротша за вісімдесят символів", False, False, False),
    ("x" * 80, False, False, True),
    ("дивись https://example.com/a", False, False, True),
    ("Відбій повітряної тривоги! Підписатися", False, True, True),
    ("коротко", False, True, False),
    ("Куба почала мобілізацію, кажуть ЗМІ", True, False, True),
    ("лол", True, False, False),
    ("/summary_last_day " + "x" * 100, False, False, False),
    (None, True, False, False),
])
def test_candidates(text, has_media, channel, expected):
    assert news.is_candidate(text, has_media=has_media, forwarded_from_channel=channel) is expected


def test_urls_are_normalized_and_channel_signatures_ignored():
    text = (
        "https://www.instagram.com/reel/AbC/?igsh=xx https://t.me/kiev_kyiv1 "
        "https://t.me/kiev_kyiv1/123 https://x.com/a/status/1?s=46&t=zz https://t.me/some_bot"
    )
    assert news.extract_urls(text) == ["instagram.com/reel/AbC", "t.me/kiev_kyiv1/123", "x.com/a/status/1"]


def test_channel_forward_detected():
    assert news.from_channel(NS(forward_origin=NS(type="channel")))
    assert not news.from_channel(NS(forward_origin=NS(type="user")))
    assert not news.from_channel(NS(forward_origin=None))


# --- пошук оригіналу ---

def vec(*xs):
    norm = math.sqrt(sum(x * x for x in xs))
    return [x / norm for x in xs]


def post(message_id, user_id=1, ts=NOW, text="новина", emb=None, urls=(), media_hash=None, reply_to=None, kind="text"):
    return news.Post(message_id, user_id, ts, kind, text, list(urls), media_hash, emb, reply_to)


@pytest.fixture
def judge(monkeypatch):
    """Підміняє обидва запитання судді; повертає журнал викликів."""
    calls = {"judge": [], "new_info": [], "answer": (0, 0.95), "p_new": 0.05}

    async def fake_judge(p, top):
        calls["judge"].append([o.message_id for _, o in top])
        return calls["answer"]

    async def fake_new_info(original, p):
        calls["new_info"].append(original.message_id)
        return calls["p_new"]

    monkeypatch.setattr(news, "_judge", fake_judge)
    monkeypatch.setattr(news, "_new_info_probability", fake_new_info)
    return calls


async def test_same_url_is_banka_with_first_post(judge):
    recent = [post(1, user_id=2, ts=NOW - 600, urls=["x.com/a/1"]),
              post(2, user_id=3, ts=NOW - 300, urls=["x.com/a/1"])]
    verdict = await news.find_original(post(3, urls=["x.com/a/1"]), recent)
    assert verdict.reason == "url" and verdict.original.message_id == 1
    assert judge["judge"] == []


async def test_own_posts_replies_and_old_posts_are_ignored(judge):
    same = vec(1, 0, 0)
    recent = [
        post(1, user_id=1, ts=NOW - 60, emb=same),                      # власний пост
        post(2, user_id=2, ts=NOW - 60, emb=same),                      # на нього відповідають
        post(3, user_id=2, ts=NOW - config.BANKA_WINDOW_HOURS * 3600 - 1, emb=same),  # застарий
    ]
    assert await news.find_original(post(4, emb=same, reply_to=2), recent) is None
    assert judge["judge"] == [] and judge["new_info"] == []


async def test_near_identical_text_skips_judge_but_checks_new_info(judge):
    recent = [post(1, user_id=2, ts=NOW - 60, emb=vec(1, 0, 0))]
    verdict = await news.find_original(post(2, emb=vec(1, 0.01, 0)), recent)
    assert verdict.reason == "near_identical"
    assert judge["judge"] == [] and judge["new_info"] == [1]


async def test_update_with_new_facts_is_not_banka(judge):
    """Міст закрили в один бік → тепер в обидва: та сама подія, але новий стан."""
    judge["p_new"] = 0.99
    recent = [post(1, user_id=2, ts=NOW - 1380, emb=vec(1, 0, 0))]
    assert await news.find_original(post(2, emb=vec(1, 0.01, 0)), recent) is None


async def test_paraphrase_goes_to_judge(judge):
    recent = [post(1, user_id=2, ts=NOW - 3600, emb=vec(1, 1, 0)),
              post(2, user_id=3, ts=NOW - 1800, emb=vec(0, 0, 1))]   # інша тема — не кандидат
    verdict = await news.find_original(post(3, emb=vec(1, 0.2, 0.6)), recent)
    assert judge["judge"] == [[1]]
    assert verdict.reason == "judge" and verdict.original.message_id == 1


@pytest.mark.parametrize("answer, p_new", [((None, 0.9), 0.0), ((0, 0.7), 0.0), ((0, 0.95), 0.9)])
async def test_judge_thresholds(judge, answer, p_new):
    judge["answer"], judge["p_new"] = answer, p_new
    recent = [post(1, user_id=2, ts=NOW - 3600, emb=vec(1, 1, 0))]
    assert await news.find_original(post(2, emb=vec(1, 0.2, 0.6)), recent) is None


async def test_same_video_preview_is_strong_signal(judge):
    """Той самий ролик двічі: підписи різні, прев'ю те саме."""
    recent = [post(1, user_id=2, ts=NOW - 36000, emb=vec(1, 1, 0), media_hash=0b1011, kind="video")]
    verdict = await news.find_original(
        post(2, emb=vec(1, 0.5, 0.2), media_hash=0b1010, kind="video"), recent
    )
    assert verdict.reason == "media" and judge["judge"] == []


async def test_matching_preview_with_unrelated_text_is_ignored(judge):
    """Чорні кадри-прев'ю збігаються в різних відео — потрібен і схожий текст."""
    judge["answer"] = (None, 0.9)
    recent = [post(1, user_id=2, ts=NOW - 600, emb=vec(0, 0, 1), media_hash=0, kind="video")]
    assert await news.find_original(post(2, emb=vec(1, 0, 0), media_hash=0, kind="video"), recent) is None
    assert judge["new_info"] == []


# --- обробка поста ---

class FakeBot:
    def __init__(self, files=None):
        self.files = files or {}

    async def get_file(self, file_id):
        data = self.files[file_id]

        async def download_as_bytearray():
            return bytearray(data)
        return NS(download_as_bytearray=download_as_bytearray)


class FakeMsg:
    def __init__(self, text=None, caption=None, photo=None, user_id=5, forward_origin=None, message_id=900):
        self.message_id = message_id
        self.text = text
        self.caption = caption
        self.photo = photo or []
        self.document = None
        self.video = self.animation = self.video_note = self.voice = self.audio = None
        self.sticker = self.poll = None
        self.from_user = NS(id=user_id, full_name="Оля", is_bot=False)
        self.forward_origin = forward_origin
        self.reply_to_message = None
        self.date = datetime.fromtimestamp(NOW, timezone.utc)
        self.replies = []

    async def reply_text(self, text, **kwargs):
        self.replies.append(text)
        return NS(message_id=self.message_id + 1, date=self.date)


CHAT = NS(id=CHAT_ID, username=None)


def size(file_id, w, h, unique=None):
    return NS(file_id=file_id, file_unique_id=unique or f"u-{file_id}", width=w, height=h)


@pytest.fixture
def svc(monkeypatch):
    """Підміняє БД, моделі й відповідь; повертає журнал."""
    log = {"db": [], "banka": [], "news_p": 0.9, "verdict": None, "duplicate": None, "photos": [],
           "same": 0.95, "classified": [], "shot": "", "read": []}

    async def fake_db_call(func, *args, **kwargs):
        name = func.__name__
        log["db"].append((name, args, kwargs))
        if name == "get_duplicate_photo_message_id":
            return log["duplicate"]
        if name == "photos_with_hash":
            return log["photos"]
        if name == "recent_news_items":
            return []
        return None

    async def fake_send_banka(msg, chat, original, what):
        log["banka"].append((original, what))

    async def fake_news_p(text):
        log["classified"].append(text)
        return log["news_p"]

    async def fake_embed(text):
        return vec(1, 0, 0)

    async def fake_find_original(p, recent):
        return log["verdict"]

    async def fake_same(a, b):
        return log["same"]

    monkeypatch.setattr(service, "db_call", fake_db_call)
    monkeypatch.setattr(service, "send_banka", fake_send_banka)
    monkeypatch.setattr(news, "news_probability", fake_news_p)
    monkeypatch.setattr(news, "embed", fake_embed)
    monkeypatch.setattr(news, "find_original", fake_find_original)
    async def fake_screenshot(data, chat_id=None):
        log["read"].append(data)
        if isinstance(log["shot"], Exception):
            raise log["shot"]
        return log["shot"]

    monkeypatch.setattr(media, "same_picture_probability", fake_same)
    monkeypatch.setattr(media, "screenshot_text", fake_screenshot)
    return log


def names(log):
    return [n for n, _, _ in log["db"]]


async def test_short_chatter_costs_nothing(svc):
    await service.check_message(FakeBot(), FakeMsg(text="ага, і я так думаю"), CHAT)
    assert svc["classified"] == [] and svc["db"] == [] and svc["banka"] == []


async def test_news_is_stored_and_banka_sent(svc):
    svc["verdict"] = news.Verdict(post(10, user_id=2), "judge", 0.7, 0.9, 0.05)
    await service.check_message(FakeBot(), FakeMsg(text="Новина " + "x" * 100), CHAT)
    assert "add_news_item" in names(svc)
    assert svc["banka"] == [(10, "новина")]


async def test_chatter_classified_as_not_news_is_not_stored(svc):
    svc["news_p"] = 0.1
    await service.check_message(FakeBot(), FakeMsg(text="довга репліка в розмові " + "x" * 80), CHAT)
    assert "add_news_item" not in names(svc) and svc["banka"] == []


async def test_channel_forward_skips_classifier(svc):
    msg = FakeMsg(text="Відбій повітряної тривоги! Підписатися", forward_origin=NS(type="channel"))
    await service.check_message(FakeBot(), msg, CHAT)
    assert svc["classified"] == [] and "add_news_item" in names(svc)


async def test_exact_photo_duplicate_passes_author_and_replies_once(svc):
    svc["duplicate"] = 7
    svc["verdict"] = news.Verdict(post(10, user_id=2), "judge", 0.7, 0.9, 0.05)
    files = {"small": _jpeg(_picture(3), size=(90, 67))}
    msg = FakeMsg(caption="Куба почала мобілізацію, кажуть ЗМІ", photo=[size("small", 90, 67), size("big", 1280, 960)])
    await service.check_message(FakeBot(files), msg, CHAT)
    dup_call = next(c for c in svc["db"] if c[0] == "get_duplicate_photo_message_id")
    assert dup_call[1][1] == "u-big" and dup_call[2]["user_id"] == 5
    assert svc["banka"] == [(7, "картинка")], "одна банка на пост, навіть якщо підпис теж баян"
    assert "add_news_item" in names(svc), "новину все одно записуємо як можливий оригінал"


@pytest.mark.parametrize("reply_on", [False, True])
async def test_resaved_photo(svc, monkeypatch, reply_on):
    monkeypatch.setattr(config, "BANKA_IMAGE_NEAR_REPLY", reply_on)
    pic = _picture(4)
    old_hash = media.dhash(_jpeg(pic, quality=90))
    svc["photos"] = [{"message_id": 3, "user_id": 2, "ts_utc": NOW - 86400, "phash": old_hash, "hash_file_id": "old"}]
    files = {"small": _jpeg(pic, quality=30, size=(90, 67)), "mid": _jpeg(pic, size=(640, 480)), "old": _jpeg(pic)}
    msg = FakeMsg(photo=[size("small", 90, 67), size("mid", 640, 480), size("big", 1280, 960)])
    await service.check_message(FakeBot(files), msg, CHAT)
    assert ("set_photo_hash" in names(svc))
    assert svc["banka"] == ([(3, "картинка")] if reply_on else [])


@pytest.mark.parametrize(("bits", "same", "expected"), [
    (3, 0.55, [(3, "картинка")]),  # мем 29.12: Decisions сумнівався, але хеш майже той самий
    (7, 0.55, []),                 # далі від порогу певності — вирішує Decisions
    (7, 0.95, [(3, "картинка")]),
])
async def test_near_photo_sure_distance_skips_decisions(svc, monkeypatch, bits, same, expected):
    monkeypatch.setattr(config, "BANKA_IMAGE_NEAR_REPLY", True)
    files = {"small": _jpeg(_picture(6), size=(90, 67)), "old": _jpeg(_picture(6))}
    new_hash = media.dhash(files["small"])
    flipped = new_hash ^ ((1 << bits) - 1)  # рівно `bits` різних бітів
    svc["same"] = same
    svc["photos"] = [{"message_id": 3, "user_id": 2, "ts_utc": NOW - 3600, "phash": flipped, "hash_file_id": "old"}]
    await service.check_message(FakeBot(files), FakeMsg(photo=[size("small", 90, 67)]), CHAT)
    assert svc["banka"] == expected


async def test_resaved_own_photo_is_not_banka(svc, monkeypatch):
    monkeypatch.setattr(config, "BANKA_IMAGE_NEAR_REPLY", True)
    pic = _picture(5)
    svc["photos"] = [{"message_id": 3, "user_id": 5, "ts_utc": NOW - 600,
                      "phash": media.dhash(_jpeg(pic)), "hash_file_id": "old"}]
    files = {"small": _jpeg(pic, size=(90, 67))}
    await service.check_message(FakeBot(files), FakeMsg(photo=[size("small", 90, 67)]), CHAT)
    assert svc["banka"] == []


BEZUHLA = ("Ми з Claude розколупали мій e-ink планшет на Android 11 і перепрошили його на Debian Linux. "
           "Тепер він вічний. 2027-ий рік, привіт.")


def screenshot_msg(caption="краса ж"):
    return FakeMsg(caption=caption, photo=[size("small", 90, 67), size("mid", 320, 240), size("big", 1280, 960)])


async def test_news_screenshot_with_short_caption(svc):
    """02.01: скрін допису Безуглої з X з підписом «краса ж» після того самого
    допису, пересланого з її каналу, лишився без банки."""
    svc["shot"] = BEZUHLA
    svc["verdict"] = news.Verdict(post(1545948, user_id=2), "near_identical", 0.99, None, None)
    files = {"small": _jpeg(_picture(8), size=(90, 67)), "big": b"big-bytes"}
    await service.check_message(FakeBot(files), screenshot_msg(), CHAT)
    assert svc["read"] == [b"big-bytes"], "текст читаємо з найбільшого фото до 1280 px"
    assert svc["classified"] == [], "скрін допису — як пересилання з каналу, без класифікатора"
    stored = next(c for c in svc["db"] if c[0] == "add_news_item")
    assert stored[1][5] == "краса ж\n\n" + BEZUHLA
    assert svc["banka"] == [(1545948, "новина")]


async def test_screenshot_without_caption_is_stored_as_original(svc):
    svc["shot"] = BEZUHLA
    files = {"small": _jpeg(_picture(8), size=(90, 67)), "big": b"big-bytes"}
    await service.check_message(FakeBot(files), screenshot_msg(caption=None), CHAT, record_only=True)
    stored = next(c for c in svc["db"] if c[0] == "add_news_item")
    assert stored[1][5] == BEZUHLA and svc["banka"] == []


@pytest.mark.parametrize("shot", ["", "Привіт", RuntimeError("модель недоступна")])
async def test_plain_photo_or_unreadable_screenshot_is_not_news(svc, shot):
    svc["shot"] = shot
    files = {"small": _jpeg(_picture(9), size=(90, 67)), "big": b"big-bytes"}
    await service.check_message(FakeBot(files), screenshot_msg(caption="Пупупууу"), CHAT)
    assert "add_news_item" not in names(svc) and svc["classified"] == [] and svc["banka"] == []


async def test_caption_news_does_not_read_screenshot(svc):
    files = {"small": _jpeg(_picture(8), size=(90, 67))}
    await service.check_message(FakeBot(files), screenshot_msg(caption="Новина з підписом " + "x" * 40), CHAT)
    assert svc["read"] == [] and "add_news_item" in names(svc)


async def test_text_chatter_does_not_read_screenshot(svc):
    await service.check_message(FakeBot(), FakeMsg(text="ок"), CHAT)
    assert svc["read"] == []


def test_read_size_prefers_largest_up_to_1280():
    assert media.read_size(screenshot_msg()).file_id == "big"
    huge = FakeMsg(photo=[size("s", 90, 67), size("m", 800, 600), size("xl", 2560, 1920)])
    assert media.read_size(huge).file_id == "m"
    assert media.read_size(FakeMsg(text="x")) is None


async def test_on_banka_only_in_panbot_chats(monkeypatch):
    created = []
    monkeypatch.setattr(config, "PANBOT_CHAT_IDS", {CHAT_ID})
    context = NS(bot=None, application=NS(create_task=lambda coro, update=None: (created.append(coro), coro.close())))

    msg = FakeMsg(text="x" * 100)
    await service.on_banka(NS(message=msg, effective_chat=NS(id=-1)), context)
    assert created == []
    msg.from_user = None
    await service.on_banka(NS(message=msg, effective_chat=CHAT), context)
    assert created == []
    msg.from_user = NS(id=5, full_name="Оля", is_bot=False)
    await service.on_banka(NS(message=msg, effective_chat=CHAT), context)
    assert len(created) == 1
    msg.from_user = NS(id=42, full_name="Інший бот", is_bot=True)
    await service.on_banka(NS(message=msg, effective_chat=CHAT), context)
    assert len(created) == 1, "сторонніх ботів не перевіряємо"


@pytest.mark.parametrize("anon_id", [1087968824, 136817688])
async def test_on_banka_anonymous_sender_is_record_only(monkeypatch, anon_id):
    calls = []

    async def fake_check(bot, msg, chat, record_only=False):
        calls.append(record_only)

    monkeypatch.setattr(config, "PANBOT_CHAT_IDS", {CHAT_ID})
    monkeypatch.setattr(service, "check_message", fake_check)
    tasks = []
    context = NS(bot=None, application=NS(create_task=lambda coro, update=None: tasks.append(coro)))
    msg = FakeMsg(text="x" * 100)
    msg.from_user = NS(id=anon_id, full_name="Group", is_bot=True)
    await service.on_banka(NS(message=msg, effective_chat=CHAT), context)
    await tasks[0]
    assert calls == [True]


async def test_record_only_stores_news_and_hash_without_banka(svc, monkeypatch):
    """Новина від анонімного адміна 02.01 («щоб вважатись багатим») не потрапила
    в news_items, і той самий пост учасника через 6 хвилин лишився без банки."""
    monkeypatch.setattr(config, "BANKA_IMAGE_NEAR_REPLY", True)
    svc["duplicate"] = 7
    svc["verdict"] = news.Verdict(post(10, user_id=2), "judge", 0.7, 0.9, 0.05)
    pic = _picture(7)
    svc["photos"] = [{"message_id": 3, "user_id": 2, "ts_utc": NOW - 600,
                      "phash": media.dhash(_jpeg(pic)), "hash_file_id": "old"}]
    files = {"small": _jpeg(pic, size=(90, 67))}
    msg = FakeMsg(caption="Щоб вважатися багатим в Україні, треба заробляти $5000, — WID " + "x" * 60,
                  photo=[size("small", 90, 67)], user_id=1087968824)
    await service.check_message(FakeBot(files), msg, CHAT, record_only=True)
    assert svc["banka"] == []
    assert "get_duplicate_photo_message_id" not in names(svc) and "photos_with_hash" not in names(svc)
    assert "set_photo_hash" in names(svc) and "add_news_item" in names(svc)
    stored = next(c for c in svc["db"] if c[0] == "add_news_item")
    assert stored[1][2] == 1087968824


def test_mention_escapes_name():
    assert service.mention(NS(id=7, full_name="<Петро & Ко>")) == '<a href="tg://user?id=7">&lt;Петро &amp; Ко&gt;</a>'


async def test_send_banka_has_no_chat_history(monkeypatch):
    seen = {}

    class FakeEngine:
        async def generate_response(self, **kwargs):
            seen.update(kwargs)
            return "Знову баян"

    async def fake_db_call(func, *args, **kwargs):
        seen.setdefault("db", []).append(func.__name__)
        return "" if func.__name__ == "get_traits_block" else None

    monkeypatch.setattr(service, "_panbot", lambda: FakeEngine())
    monkeypatch.setattr(service, "db_call", fake_db_call)
    msg = FakeMsg(text="x")
    await service.send_banka(msg, CHAT, 42, "новина")
    assert seen["history"] == []
    assert "/c/777/42" in seen["user_message"] and config.BANKA_JAR_URL in seen["user_message"]
    assert msg.replies == ['<a href="tg://user?id=5">Оля</a>, банка! 🫙\nЗнову баян']
    assert "add_message" in seen["db"]
