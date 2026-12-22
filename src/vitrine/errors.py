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

from .exceptions import BannedError, ExpiredButtonError, UsageError, UserFacingError
from .injection import Invocation, Providers, resolve_kwargs
from .markdown import Md, code
from .screens import Screen

logger = logging.getLogger("vitrine.errors")

ErrorHandler = Callable[..., Awaitable[Any]]
H = TypeVar("H", bound=ErrorHandler)


async def _answer_or_reply(
    update: Any, text: str, *, show_alert: bool = False, fallback: bool = True
) -> None:
    """Lightweight fallback UX when a handler doesn't render a screen.

    ``fallback=False`` drops the text when a button press can't be answered (it
    is too old), rather than posting it to the chat.
    """
    query = getattr(update, "callback_query", None) if update else None
    if query is not None:
        try:
            await query.answer(text[:200], show_alert=show_alert)
            return
        except TelegramError as exc:
            logger.debug("could not answer callback query: %s", exc)
            if not fallback:
                return

    message = getattr(update, "effective_message", None) if update else None
    if message is not None:
        try:
            await message.reply_text(text)
        except TelegramError as exc:
            logger.debug("could not send error reply: %s", exc)


class ErrorRegistry:
    def __init__(self) -> None:
        self._handlers: dict[type[BaseException], ErrorHandler] = {}
        self._register_defaults()
        self._defaults = dict(self._handlers)

    def on(self, exc_type: type[BaseException]) -> Callable[[H], H]:
        """Decorator: register (or override) UX for an exception type."""

        def register(fn: H) -> H:
            self._handlers[exc_type] = fn
            return fn

        return register

    def handlers(self) -> list[ErrorHandler]:
        return list(self._handlers.values())

    def customized(self, exc_type: type[BaseException]) -> bool:
        """Whether the app replaced the built-in handler of this very type."""
        return self._handlers.get(exc_type) is not self._defaults.get(exc_type)

    def find(self, error: BaseException) -> ErrorHandler | None:
        """Most specific registered handler wins, walking the MRO."""
        for cls in type(error).__mro__:
            handler = self._handlers.get(cls)  # type: ignore[arg-type]
            if handler is not None:
                return handler

        return None

    async def dispatch(
        self, error: BaseException, inv: Invocation, providers: Providers
    ) -> None:
        """Run the matching handler; render a returned Screen into the current one."""
        handler = self.find(error)
        if handler is None:
            await self._last_resort(error, inv)
            return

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
            await self._last_resort(error, inv)
            return

        if isinstance(result, Screen) and inv.update is not None:
            await inv.delivery.render(inv.update, result)

    async def _last_resort(self, error: BaseException, inv: Invocation) -> None:
        logger.exception("unhandled error in %s", inv.handler_name, exc_info=error)
        await _answer_or_reply(inv.update, "Something went wrong. Please try again.")

    def _register_defaults(self) -> None:
        @self.on(Exception)
        async def unexpected(error: BaseException, update: Any) -> None:
            logger.exception("unhandled error", exc_info=error)
            await _answer_or_reply(update, "Something went wrong. Please try again.")

        @self.on(UserFacingError)
        async def user_facing(error: UserFacingError, update: Any) -> None:
            await _answer_or_reply(
                update,
                error.message,
                show_alert=error.show_alert,
                # only of interest to whoever pressed, not to the whole chat
                fallback=not isinstance(error, ExpiredButtonError),
            )

        @self.on(BannedError)
        async def banned(error: BannedError, update: Any) -> None:
            # only presses, and never as a message: replying to a banned user
            # would let them make the bot spam a group
            if getattr(update, "callback_query", None) is not None:
                await _answer_or_reply(
                    update, error.message, show_alert=error.show_alert, fallback=False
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
        async def telegram_error(error: TelegramError, update: Any) -> None:
            logger.warning("telegram API error: %s", error)
            await _answer_or_reply(update, "Telegram hiccuped. Please try again.")
