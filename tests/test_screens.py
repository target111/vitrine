"""Screen value object + Delivery transitions (edit, reply, proactive, replace)."""

from __future__ import annotations

from typing import Any

import pytest
from conftest import FakeQuery, make_message, make_update
from telegram import LinkPreviewOptions
from telegram.constants import KeyboardButtonStyle
from telegram.error import BadRequest, RetryAfter

from vitrine import Bot
from vitrine.callbacks import CallbackData
from vitrine.markdown import Md, bold
from vitrine.screens import Button, Document, Photo, Screen, media_kind
from vitrine.testing import TestClient


def test_screen_is_a_value_object_no_update_needed():
    screen = Screen(
        text=Md().heading("Hi there!").line("choose ", bold("wisely")),
        keyboard=[[Button("Go", callback="x"), Button("Docs", url="https://example.com")]],
    )
    text, parse_mode = screen.content()
    assert parse_mode == "MarkdownV2"
    assert text == "*Hi there\\!*\nchoose *wisely*"

    markup = screen.markup()
    assert markup is not None
    assert markup.inline_keyboard[0][0].callback_data == "x"
    assert markup.inline_keyboard[0][1].url == "https://example.com"


def test_button_style_passes_through():
    markup = Screen(
        keyboard=[
            [
                Button("Confirm", callback="ok", style="success"),
                Button("Delete", callback="rm", style=KeyboardButtonStyle.DANGER),
                Button("Plain", callback="p"),
            ]
        ],
    ).markup()
    assert markup is not None
    row = markup.inline_keyboard[0]
    assert row[0].style == "success"
    assert row[1].style == "danger"
    assert row[2].style is None


def test_button_rejects_unknown_style():
    with pytest.raises(ValueError, match="unknown button style"):
        Button("Bad", callback="x", style="blue")  # type: ignore[arg-type]


def test_media_kind_detects_all_types():
    assert media_kind(make_message(text="plain")) is None
    assert media_kind(make_message(photo=True)) == "photo"
    assert media_kind(make_message(document=True)) == "document"


async def test_reply_when_not_a_callback(delivery, fake_bot):
    update = make_update(text="/start")
    await delivery.render(update, Screen(text="hello"))

    sends = fake_bot.calls_to("send_message")
    assert sends[0]["chat_id"] == 1 and sends[0]["text"] == "hello"


async def test_proactive_send_to_arbitrary_chat(delivery, fake_bot):
    await delivery.send(987654, Screen(text="heads up"))
    assert fake_bot.calls_to("send_message")[0]["chat_id"] == 987654


async def test_edit_in_place_for_callback(delivery, fake_bot):
    old = make_message(text="old")
    update = make_update(query=FakeQuery(data="x", message=old))
    await delivery.render(update, Screen(text="new"))

    edit = fake_bot.calls_to("edit_message_text")[0]
    assert edit["message_id"] == old.message_id and edit["text"] == "new"
    assert not fake_bot.calls_to("send_message")


async def test_fresh_forces_new_message(delivery, fake_bot):
    update = make_update(query=FakeQuery(data="x", message=make_message(text="old")))
    await delivery.render(update, Screen(text="new"), fresh=True)
    assert fake_bot.calls_to("send_message")
    assert not fake_bot.calls_to("edit_message_text")


async def test_not_modified_is_swallowed(delivery, fake_bot):
    old = make_message(text="same")
    fake_bot.fail_once("edit_message_text", BadRequest("Message is not modified"))

    result = await delivery.edit(old, Screen(text="same"))
    assert result is old
    assert not fake_bot.calls_to("send_message")  # no replacement attempted


async def test_text_to_media_sends_before_deleting(delivery, fake_bot):
    old = make_message(text="text era")
    await delivery.edit(old, Screen(text="caption", media=Photo(b"png-bytes")))

    methods = [name for name, _ in fake_bot.calls]
    assert methods == ["send_photo", "delete_message"]  # replacement first, delete last
    assert fake_bot.calls_to("delete_message")[0]["message_id"] == old.message_id
    assert fake_bot.calls_to("send_photo")[0]["caption"] == "caption"


async def test_media_to_text_sends_before_deleting(delivery, fake_bot):
    old = make_message(photo=True)
    await delivery.edit(old, Screen(text="back to text"))

    methods = [name for name, _ in fake_bot.calls]
    assert methods == ["send_message", "delete_message"]


async def test_failed_replacement_send_keeps_old_message(delivery, fake_bot):
    old = make_message(text="precious")
    fake_bot.fail_once("send_photo", BadRequest("boom"))
    try:
        await delivery.edit(old, Screen(media=Photo(b"x")))
    except BadRequest:
        pass

    assert not fake_bot.calls_to("delete_message")  # never deleted without a replacement


async def test_media_to_media_edits_in_place(delivery, fake_bot):
    old = make_message(photo=True)
    await delivery.edit(old, Screen(text="cap", media=Photo(b"new-bytes")))

    assert fake_bot.calls_to("edit_message_media")
    assert not fake_bot.calls_to("delete_message")


async def test_file_id_cached_and_reused(delivery, fake_bot):
    photo = Photo(b"same-bytes")
    await delivery.send(1, Screen(media=photo))
    await delivery.send(2, Screen(media=photo))

    first, second = fake_bot.calls_to("send_photo")
    assert isinstance(first["photo"], bytes)
    assert isinstance(second["photo"], str) and second["photo"].startswith("fid-")


async def test_rejected_file_id_triggers_one_reupload(delivery, fake_bot):
    photo = Photo(b"payload")
    await delivery.send(1, Screen(media=photo))  # populates the cache
    fake_bot.fail_once("send_photo", BadRequest("Wrong file identifier/HTTP URL specified"))
    await delivery.send(1, Screen(media=photo))

    sends = fake_bot.calls_to("send_photo")
    assert len(sends) == 3
    assert isinstance(sends[1]["photo"], str)  # tried the cached id
    assert isinstance(sends[2]["photo"], bytes)  # re-uploaded the source

    # and the cache learned the fresh id: a fourth send uses a file_id again
    await delivery.send(1, Screen(media=photo))
    assert isinstance(fake_bot.calls_to("send_photo")[3]["photo"], str)


async def test_edit_falls_back_to_replace_on_hard_failure(delivery, fake_bot):
    old = make_message(text="old")
    fake_bot.fail_once("edit_message_text", BadRequest("Message can't be edited"))
    await delivery.edit(old, Screen(text="new"))

    methods = [name for name, _ in fake_bot.calls]
    assert methods == ["edit_message_text", "send_message", "delete_message"]


async def test_send_only_options_are_left_out_of_edits(delivery, fake_bot):
    """One view serves a command (send) and a button (edit)."""
    extra = {"disable_notification": True, "protect_content": True, "read_timeout": 5}
    await delivery.send(1, Screen(text="v", extra=extra))
    await delivery.edit(make_message(text="old"), Screen(text="v", extra=extra))

    assert fake_bot.calls_to("send_message")[0]["protect_content"] is True
    edit = fake_bot.calls_to("edit_message_text")[0]
    assert edit["read_timeout"] == 5
    assert "disable_notification" not in edit and "protect_content" not in edit


async def test_link_preview_options_in_extra_replace_link_preview():
    options = LinkPreviewOptions(url="https://example.com")
    screen = Screen(text="v", extra={"link_preview_options": options})
    async with TestClient(Bot(token="123:TEST")) as client:
        message = await client.bot.delivery.send(1, screen)
        await client.bot.delivery.edit(message, screen)
        calls = client.requests[-2:]

    assert [call.method for call in calls] == ["sendMessage", "editMessageText"]
    for call in calls:
        assert call.params["link_preview_options"] == {"url": "https://example.com"}


async def test_media_options_reach_a_media_edit(delivery, fake_bot):
    screen = Screen(
        media=Photo(b"new", filename="cat.png"),
        extra={"has_spoiler": True, "disable_notification": True},
    )
    await delivery.edit(make_message(photo=True), screen)

    edit = fake_bot.calls_to("edit_message_media")[0]
    assert edit["media"].has_spoiler is True
    assert edit["media"].media.filename == "cat.png"
    assert "has_spoiler" not in edit and "disable_notification" not in edit


async def test_a_misspelled_option_still_raises():
    bot = Bot(token="123:TEST")

    @bot.callback(GoCB)
    async def go():
        return Screen(text="x", extra={"disable_notifcation": True})

    errors = []

    @bot.on_error(TypeError)
    async def failed(error):
        errors.append(str(error))

    async with TestClient(bot) as client:
        await client.bot.delivery.send(42, Screen(text="menu"))
        await client.press(GoCB())

    assert len(errors) == 1 and "disable_notifcation" in errors[0]


async def test_a_file_id_is_cached_per_media_kind(delivery, fake_bot):
    await delivery.send(1, Screen(media=Photo(b"same-bytes")))
    await delivery.send(1, Screen(media=Document(b"same-bytes")))

    assert isinstance(fake_bot.calls_to("send_document")[0]["document"], bytes)


# --------------------------------------------------------------- forum topics


class GoCB(CallbackData, prefix="screens_go"):
    pass


FORUM = {"id": -100, "type": "supergroup", "title": "Forum", "is_forum": True}


def in_forum(message: dict[str, Any], **fields: Any) -> dict[str, Any]:
    return {"message_id": 5, "date": 1, "chat": FORUM, **message, **fields}


@pytest.mark.parametrize(
    ("fields", "extra", "thread"),
    [
        ({"message_thread_id": 77, "is_topic_message": True}, {}, 77),
        # in a plain group it is only a reply chain, which can't be sent to
        ({"message_thread_id": 77}, {}, None),
        (
            {"message_thread_id": 77, "is_topic_message": True},
            {"message_thread_id": 9},
            9,
        ),
    ],
)
async def test_a_reply_stays_in_its_topic(fields, extra, thread):
    bot = Bot(token="123:TEST")

    @bot.message()
    async def reply():
        return Screen(text="hi", extra=extra)

    user = {"id": 1, "is_bot": False, "first_name": "U"}
    async with TestClient(bot) as client:
        (call,) = await client.feed(
            {"message": in_forum({"from": user, "text": "x"}, **fields)}
        )

    assert call.params.get("message_thread_id") == thread


async def test_a_replacement_stays_in_its_topic():
    bot = Bot(token="123:TEST")

    @bot.callback(GoCB)
    async def go():
        return Screen(media=Photo(b"png"))

    message = in_forum({"text": "menu"}, message_thread_id=77, is_topic_message=True)
    chat_id, message_id = FORUM["id"], message["message_id"]
    async with TestClient(bot) as client:
        client.telegram.messages[chat_id, message_id] = message
        calls = await client.press(GoCB(), message_id=message_id, chat_id=chat_id)

    assert [c.method for c in calls][:2] == ["sendPhoto", "deleteMessage"]
    assert calls[0].params["message_thread_id"] == 77


# --------------------------------------------------------------- try_send


async def test_one_blocked_user_does_not_end_the_loop():
    async with TestClient(Bot(token="123:TEST")) as client:
        client.telegram.fail(
            "sendMessage", "Forbidden: bot was blocked by the user", code=403
        )
        delivery = client.bot.delivery
        sent = [await delivery.try_send(chat, Screen(text="hi")) for chat in (1, 2)]

    assert sent[0] is None
    assert sent[1] is not None and sent[1].chat_id == 2


async def test_try_send_waits_out_flood_control(delivery, fake_bot):
    fake_bot.fail_once("send_message", RetryAfter(0))

    assert await delivery.try_send(1, Screen(text="hi")) is not None
    assert len(fake_bot.calls_to("send_message")) == 2
