"""Rich messages, through PTB's real request path."""

from __future__ import annotations

import pytest

from vitrine import Bot, Button, Photo, Rich, Screen
from vitrine.callbacks import CallbackData
from vitrine.testing import TestClient


class RichCB(CallbackData, prefix="rich_test"):
    to: str


SCREENS = {
    "rich": Screen(rich=Rich(html="<h2>new</h2>")),
    "text": Screen(text="plain"),
    "photo": Screen(media=Photo(b"png")),
}


def build_bot() -> Bot:
    bot = Bot(token="123:TEST")

    @bot.command("rich")
    async def rich():
        return Screen(
            rich=Rich(html="<h2>Day 1</h2>", detect_entities=False),
            keyboard=[[Button("Go", callback=RichCB(to="text"))]],
            extra={"disable_notification": True},
        )

    @bot.command("text")
    async def text():
        return SCREENS["text"]

    @bot.command("photo")
    async def photo():
        return SCREENS["photo"]

    @bot.callback(RichCB)
    async def go(data: RichCB):
        return SCREENS[data.to]

    return bot


def methods(calls):
    return [c.method for c in calls if c.method != "answerCallbackQuery"]


async def test_send():
    async with TestClient(build_bot()) as client:
        (call,) = await client.send("/rich")

    assert call.method == "sendRichMessage"
    assert call.params["rich_message"] == {
        "html": "<h2>Day 1</h2>",
        "skip_entity_detection": True,
    }
    assert call.params["disable_notification"] is True
    assert call.params["reply_markup"]["inline_keyboard"][0][0]["text"] == "Go"
    assert "text" not in call.params and "link_preview_options" not in call.params
    assert call.text == "<h2>Day 1</h2>"


async def test_delivery_send_returns_a_message():
    async with TestClient(build_bot()) as client:
        message = await client.bot.delivery.send(7, SCREENS["rich"])
        assert message.chat_id == 7 and message.message_id


async def test_api_kwargs_reach_telegram_on_sends_and_edits():
    screen = Screen(rich=Rich(html="x"), extra={"api_kwargs": {"new_option": 1}})
    async with TestClient(build_bot()) as client:
        message = await client.bot.delivery.send(7, screen)
        await client.bot.delivery.edit(message, screen)
        calls = client.requests[-2:]

    assert methods(calls) == ["sendRichMessage", "editMessageText"]
    for call in calls:
        assert call.params["new_option"] == 1
        assert "api_kwargs" not in call.params


async def test_text_edits_into_rich_in_place():
    async with TestClient(build_bot()) as client:
        await client.send("/text")
        calls = await client.press(RichCB(to="rich"))

    assert methods(calls) == ["editMessageText"]
    edit = next(c for c in calls if c.method == "editMessageText")
    assert edit.params["rich_message"] == {"html": "<h2>new</h2>"}
    assert "text" not in edit.params


async def test_rich_edits_into_text_in_place():
    async with TestClient(build_bot()) as client:
        await client.send("/rich")
        calls = await client.press(RichCB(to="text"))
        assert methods(calls) == ["editMessageText"]
        assert client.last_text() == "plain"


@pytest.mark.parametrize(
    ("start", "to", "send"),
    [("/photo", "rich", "sendRichMessage"), ("/rich", "photo", "sendPhoto")],
)
async def test_media_transitions_replace(start, to, send):
    async with TestClient(build_bot()) as client:
        await client.send(start)
        assert methods(await client.press(RichCB(to=to))) == [send, "deleteMessage"]


async def test_unchanged_edit_is_ignored():
    async with TestClient(build_bot()) as client:
        await client.send("/rich")
        client.telegram.fail("editMessageText", "Bad Request: message is not modified")
        assert methods(await client.press(RichCB(to="rich"))) == ["editMessageText"]


def test_markdown_and_rtl():
    assert Rich(markdown="# hi", rtl=True).to_api() == {"markdown": "# hi", "is_rtl": True}


def test_invalid_combinations():
    for kwargs in ({}, {"html": "a", "markdown": "b"}):
        with pytest.raises(ValueError, match="exactly one"):
            Rich(**kwargs)
    for kwargs in ({"text": "x"}, {"media": Photo(b"x")}, {"parse_mode": "HTML"}):
        with pytest.raises(ValueError, match="rich screen"):
            Screen(rich=Rich(html="a"), **kwargs)
