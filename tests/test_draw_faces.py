"""Обличчя в малюнках: згода лише від самої людини, хто потрапляє на картинку, що йде генератору."""
from types import SimpleNamespace as NS

import pytest
from telegram import MessageEntity

import src.draw.faces as faces
import src.draw.handler as draw
import src.tools.config as config

CHAT_ID = -100500


class FakeMsg:
    def __init__(self, user_id=1, name="Петро", text="ботяндра, намалюй мене", reply_to=None,
                 entities=None, chat_type="supergroup", chat_id=CHAT_ID, bot=None):
        self.text = text
        self.caption = None
        self.from_user = NS(id=user_id, full_name=name, is_bot=False)
        self.chat = NS(id=chat_id, type=chat_type)
        self.reply_to_message = reply_to
        self._entities = entities or {}
        self._bot = bot
        self.replies = []

    def parse_entities(self, types):
        return {e: t for e, t in self._entities.items() if e.type in types}

    def get_bot(self):
        return self._bot

    async def reply_text(self, text, **kwargs):
        self.replies.append(text)


@pytest.fixture
def db(monkeypatch):
    """Згоди в пам'яті замість Postgres."""
    state = {"consents": {}, "users": {}}

    async def fake_db_call(func, *args, **kwargs):
        name = func.__name__
        if name == "set_face_consent":
            state["consents"][args[0]] = args[1]
        elif name == "revoke_face_consent":
            return state["consents"].pop(args[0], "x") != "x"
        elif name == "get_face_consents":
            return {u: state["consents"][u] for u in args[0] if u in state["consents"]}
        elif name == "find_user_by_username":
            return state["users"].get(args[1].lower())
        return None

    monkeypatch.setattr(faces, "db_call", fake_db_call)
    monkeypatch.setattr(config, "IMAGE_CHAT_IDS", {CHAT_ID})
    monkeypatch.setattr(config, "BOT_USER_ID", 777)
    return state


def update(msg):
    return NS(effective_message=msg)


# --- згода ---

async def test_face_on_records_only_the_sender(db):
    msg = FakeMsg(user_id=42)
    await faces.cmd_face_on(update(msg), None)
    assert db["consents"] == {42: None}, "згода — лише відправника, з аватарки"
    assert "/face_off" in msg.replies[0]


async def test_face_on_reply_to_own_photo_keeps_file_id(db):
    photo = NS(photo=[NS(file_id="small"), NS(file_id="big")], from_user=NS(id=42))
    await faces.cmd_face_on(update(FakeMsg(user_id=42, reply_to=photo)), None)
    assert db["consents"] == {42: "big"}, "найбільший розмір"


async def test_face_on_cannot_take_someone_elses_photo(db):
    photo = NS(photo=[NS(file_id="big")], from_user=NS(id=99))
    msg = FakeMsg(user_id=42, reply_to=photo)
    await faces.cmd_face_on(update(msg), None)
    assert db["consents"] == {} and msg.replies == [faces.ON_FOREIGN_PHOTO_TEXT]


async def test_face_on_ignored_in_chats_without_drawing(db):
    msg = FakeMsg(chat_id=-1009)
    await faces.cmd_face_on(update(msg), None)
    assert db["consents"] == {} and msg.replies == [faces.NOT_HERE_TEXT]


async def test_face_on_works_in_private(db):
    await faces.cmd_face_on(update(FakeMsg(user_id=42, chat_type="private", chat_id=42)), None)
    assert 42 in db["consents"]


async def test_face_off_and_status(db):
    db["consents"][42] = None
    msg = FakeMsg(user_id=42)
    await faces.cmd_face_status(update(msg), None)
    await faces.cmd_face_off(update(msg), None)
    await faces.cmd_face_status(update(msg), None)
    await faces.cmd_face_off(update(msg), None)
    assert msg.replies[0].startswith("Обличчя увімкнене")
    assert msg.replies[1] == faces.OFF_TEXT and db["consents"] == {}
    assert msg.replies[2] == faces.STATUS_OFF_TEXT
    assert msg.replies[3] == faces.OFF_NOTHING_TEXT


# --- хто на картинці ---

class FakeBot:
    def __init__(self, avatars):
        self.avatars = avatars  # user_id -> file_id; None — прихована
        self.files = []

    async def get_user_profile_photos(self, user_id, limit=1):
        fid = self.avatars.get(user_id)
        if fid is None:
            return NS(total_count=0, photos=[])
        return NS(total_count=1, photos=[[NS(file_id=fid + "_s"), NS(file_id=fid)]])

    async def get_file(self, file_id):
        self.files.append(file_id)

        async def download():
            return bytearray(f"bytes:{file_id}".encode())
        return NS(download_as_bytearray=download)


async def test_candidates_from_author_reply_and_mentions(db):
    db["users"]["vovin"] = {"user_id": 5, "full_name": "Володимир"}
    mention = MessageEntity(MessageEntity.MENTION, 0, 6)
    tmention = MessageEntity(MessageEntity.TEXT_MENTION, 10, 4, user=NS(id=6, full_name="Анна"))
    bot_tag = MessageEntity(MessageEntity.MENTION, 20, 8)
    db["users"]["panbot"] = {"user_id": 777, "full_name": "PanBot"}
    reply = NS(from_user=NS(id=3, full_name="Денис", is_bot=False))
    msg = FakeMsg(reply_to=reply, entities={mention: "@vovin", tmention: "Анна", bot_tag: "@panbot"})
    people = await faces.find_candidates(msg)
    assert [(p.user_id, p.name) for p in people] == [
        (1, "Петро"), (3, "Денис"), (5, "Володимир"), (6, "Анна")
    ], "бот сам себе не кандидат"


async def test_reply_to_bot_is_not_a_candidate(db):
    reply = NS(from_user=NS(id=777, full_name="PanBot", is_bot=True))
    people = await faces.find_candidates(FakeMsg(reply_to=reply))
    assert [p.user_id for p in people] == [1]


async def test_faces_fetched_only_with_consent(db):
    db["consents"] = {1: None, 6: "own_photo", 7: None}
    db["users"]["vovin"] = {"user_id": 5, "full_name": "Володимир"}
    db["users"]["hidden"] = {"user_id": 7, "full_name": "Сашко"}
    bot = FakeBot({1: "ava1", 5: "ava5", 7: None})
    entities = {
        MessageEntity(MessageEntity.MENTION, 0, 6): "@vovin",
        MessageEntity(MessageEntity.MENTION, 7, 7): "@hidden",
        MessageEntity(MessageEntity.TEXT_MENTION, 15, 4, user=NS(id=6, full_name="Анна")): "Анна",
    }
    people = await faces.resolve_people(FakeMsg(entities=entities, bot=bot))
    by_id = {p.user_id: p for p in people}
    assert by_id[1].face == b"bytes:ava1", "автор — з аватарки"
    assert by_id[6].face == b"bytes:own_photo", "вказане фото важливіше за аватарку"
    assert by_id[5].face is None and not by_id[5].consent, "без згоди аватарку навіть не беремо"
    assert by_id[7].consent and by_id[7].face is None, "аватарка прихована"
    assert "ava5" not in bot.files


# --- що йде генератору ---

def person(uid, face=b"f"):
    return faces.Person(user_id=uid, name=f"u{uid}", role="r", consent=face is not None, face=face)


def test_pick_faces_only_with_face_and_within_limit():
    people = [person(1), person(2, face=None), person(3), person(4), person(5), person(6)]
    plan = draw.DrawPlan(image_prompt="x", caption="y",
                         faces=["F2", "f1", "F1", "F9", "boss", "F3", "F4", "F5", "F6"])
    picked = draw.pick_faces(plan, people, has_photo=False)
    assert [label for label, _ in picked] == ["F1", "F3", "F4", "F5"], "без обличчя, дублі й сміття — геть; до 4"
    with_photo = draw.pick_faces(plan, people, has_photo=True)
    assert len(with_photo) == 3, "фото для перемальовки забирає одне місце"


def test_faces_prompt_maps_labels_to_input_images():
    picked = [("F1", person(1)), ("F3", person(3))]
    text = draw.faces_prompt("F1 and F3 on a bridge", picked, has_photo=True)
    assert "Input image 1 is the photo to transform." in text
    assert "F1 is the person in input image 2" in text and "F3 is the person in input image 3" in text
    assert draw.faces_prompt("p", [], has_photo=False) == "p"


async def test_render_sends_photo_and_faces_together(monkeypatch):
    calls = []

    async def edit(**kwargs):
        calls.append(kwargs)
        import base64
        return NS(data=[NS(b64_json=base64.b64encode(b"png").decode())], usage=None)

    monkeypatch.setattr(draw, "_openai", lambda: NS(images=NS(edit=edit)))
    await draw.render("p", b"photo", [b"face1", b"face2"])
    assert [img[1] for img in calls[0]["image"]] == [b"photo", b"face1", b"face2"]


def test_people_block_tells_planner_who_has_a_face():
    people = [person(1), faces.Person(2, "Вова", "згаданий", consent=False),
              faces.Person(3, "Сашко", "згаданий", consent=True)]
    block = draw._people_block(people)
    assert "F1: u1 (r) — є фото обличчя" in block
    assert "F2: Вова (згаданий) — обличчя не дозволяв" in block
    assert "F3: Сашко (згаданий) — дозволив обличчя, але аватарка прихована" in block


def test_capabilities_explain_how_to_add_own_photo(monkeypatch):
    from src.panbot.capabilities import describe_capabilities

    monkeypatch.setattr(config, "IMAGE_CHAT_IDS", {CHAT_ID})
    text = describe_capabilities(CHAT_ID)
    for needle in ("/face_on", "/face_off", "/face_status", "лише собі"):
        assert needle in text
    monkeypatch.setattr(config, "IMAGE_CHAT_IDS", set())
    assert "/face_on" not in describe_capabilities(CHAT_ID)
