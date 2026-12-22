"""Waiting out Telegram's flood control (HTTP 429, ``RetryAfter``)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import TypeVar

from telegram.error import RetryAfter

logger = logging.getLogger("vitrine.flood")

T = TypeVar("T")

#: attempts per API call when Telegram answers with RetryAfter
_MAX_ATTEMPTS = 3


async def with_flood_control(call: Callable[[], Awaitable[T]]) -> T:
    """Run one Bot API call, waiting out Telegram's RetryAfter a few times."""
    for _ in range(_MAX_ATTEMPTS - 1):
        try:
            return await call()
        except RetryAfter as exc:
            delay = exc.retry_after
        seconds = delay.total_seconds() if isinstance(delay, timedelta) else float(delay)
        logger.info("flood control: retrying in %.1fs", seconds)
        await asyncio.sleep(seconds)
    return await call()
