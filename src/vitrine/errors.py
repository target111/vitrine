"""Typed error -> UX dispatch.

Register UX for an exception type with one decorator; dispatch picks the most
specific registered type by MRO::

    @bot.on_error(InsufficientFunds)
    async def insufficient(error, user):
        return Screen(
            text=Md().line("Not enough balance: need ", code(error.needed)),
            keyboard=[[Button("« Back", callback=MenuCB(section="wallet"))]],
        )

An error handler may return a :class:`Screen` — it is rendered *into the
current screen* (edit-in-place for callback updates, reply otherwise) — or
``None`` after doing its own thing. Friendly defaults are pre-registered for
all framework errors, and a catch-all keeps unexpected exceptions from ever
reaching the user raw.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from telegram.error import TelegramError

from .exceptions import BannedError, UsageError, UserFacingError
from .injection import Invocation, Providers, resolve_kwargs
from .markdown import Md, code
from .screens import Screen

logger = logging.getLogger("vitrine.errors")

ErrorHandler = Callable[..., Awaitable[Any]]
H = TypeVar("H", bound=ErrorHandler)


#: what a handler returns when it has dealt with the button press itself
_ANSWERED: Any = object()


async def answer_press(
    update: Any, text: str | None = None, *, show_alert: bool = False
) -> bool:
    """Answer the update's button press, which also stops the button's spinner.

    False when there is no press, or it is already answered or too old.
    """
    query = getattr(update, "callback_query", None)
    if query is None:
        return False

    try:
        await query.answer(text, show_alert=show_alert)
    except TelegramError as exc:
        logger.debug("could not answer callback query: %s", exc)
        return False
    return True


async def _answer_or_reply(
    update: Any, text: str, *, show_alert: bool = False, press_only: bool = False
) -> Any:
    """Lightweight fallback UX when a handler doesn't render a screen.

    ``press_only`` drops the text when there is no button press to answer (or
    it is too old), rather than posting it to the chat.
    """
    answered = await answer_press(update, text[:200], show_alert=show_alert)
    message = getattr(update, "effective_message", None)
    if not answered and not press_only and message is not None:
        try:
            await message.reply_text(text)
        except TelegramError as exc:
            logger.debug("could not send error reply: %s", exc)

    # a press that couldn't be answered won't take a second answer either
    return _ANSWERED if getattr(update, "callback_query", None) is not None else None


class ErrorRegistry:
    def __init__(self) -> None:
        self._handlers: dict[type[BaseException], ErrorHandler] = {}
        self._register_defaults()

    def on(self, exc_type: type[BaseException]) -> Callable[[H], H]:
        """Decorator: register (or override) UX for an exception type."""

        def register(fn: H) -> H:
            self._handlers[exc_type] = fn
            return fn

        return register

    def handlers(self) -> list[ErrorHandler]:
        return list(self._handlers.values())

    def find(self, error: BaseException) -> ErrorHandler | None:
        """Most specific registered handler wins, walking the MRO."""
        for cls in type(error).__mro__:
            handler = self._handlers.get(cls)  # type: ignore[arg-type]
            if handler is not None:
                return handler

        return None

    async def dispatch(
        self, error: BaseException, inv: Invocation, providers: Providers
    ) -> bool:
        """Run the matching handler; render a returned Screen into the current one.

        Returns whether that took care of the button press, if there was one;
        otherwise the caller still has to answer it.
        """
        handler = self.find(error)
        if handler is None:
            return await self._last_resort(error, inv)

        inv.error = error
        try:
            kwargs = await resolve_kwargs(handler, inv, providers)
            result = await handler(**kwargs)
        except Exception:
            logger.exception(
                "error handler %s itself failed while handling %r",
                getattr(handler, "__name__", handler),
                error,
            )
            return await self._last_resort(error, inv)

        if isinstance(result, Screen) and inv.update is not None:
            await inv.delivery.render(inv.update, result)
        return result is _ANSWERED

    async def _last_resort(self, error: BaseException, inv: Invocation) -> bool:
        logger.exception("unhandled error in %s", inv.handler_name, exc_info=error)
        result = await _answer_or_reply(
            inv.update, "Something went wrong. Please try again."
        )
        return result is _ANSWERED

    def _register_defaults(self) -> None:
        @self.on(Exception)
        async def unexpected(error: BaseException, update: Any) -> Any:
            logger.exception("unhandled error", exc_info=error)
            return await _answer_or_reply(update, "Something went wrong. Please try again.")

        # bans by name too: an app's handler for a broader type mustn't get them
        @self.on(BannedError)
        @self.on(UserFacingError)
        async def user_facing(error: UserFacingError, update: Any) -> Any:
            return await _answer_or_reply(
                update,
                error.message,
                show_alert=error.show_alert,
                press_only=error.press_only,
            )

        @self.on(UsageError)
        async def usage(error: UsageError, update: Any) -> Screen | None:
            message = getattr(update, "effective_message", None) if update else None
            if message is None:
                return None

            doc = Md()
            if error.hint:
                doc.line(error.hint)
            if error.usage:
                doc.line("Usage: ", code(error.usage))

            # returned, so it goes out through Delivery like any other Screen
            return Screen(text=doc)

        @self.on(TelegramError)
        async def telegram_error(error: TelegramError, update: Any) -> Any:
            logger.warning("telegram API error: %s", error)
            return await _answer_or_reply(update, "Telegram hiccuped. Please try again.")
