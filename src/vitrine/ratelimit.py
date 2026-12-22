"""Per-user / per-handler rate limiting.

Attach a throttle to any handler::

    @router.command("roll")
    @throttle(3, per=60)                      # 3 calls per user per minute
    async def roll(update):
        ...

Each handler counts each user separately; pass ``key=`` to customize (e.g.
throttle per chat, or share one bucket across handlers). On limit the default
behaviour raises :class:`RateLimitedError` (friendly UX via the error layer);
pass ``on_limit=`` for custom behaviour (it may be a no-op to drop silently).
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass
from typing import Any

from .exceptions import RateLimitedError
from .middleware import Event

_SPEC_ATTR = "__vitrine_throttle__"

KeyFn = Callable[[Event], str | None]
OnLimit = Callable[[Event, float], Awaitable[None]]


@dataclass(frozen=True)
class ThrottleSpec:
    limit: int
    per: float
    key: KeyFn | None = None
    on_limit: OnLimit | None = None


def throttle(
    limit: int,
    *,
    per: float = 60.0,
    key: KeyFn | None = None,
    on_limit: OnLimit | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Mark a handler with a sliding-window throttle."""

    def mark(fn: Callable[..., Any]) -> Callable[..., Any]:
        setattr(fn, _SPEC_ATTR, ThrottleSpec(limit, per, key, on_limit))
        return fn

    return mark


def throttle_spec(fn: Callable[..., Any]) -> ThrottleSpec | None:
    return getattr(fn, _SPEC_ATTR, None)


#: sweep cadence: every N checks, drop keys whose window has fully expired
_SWEEP_EVERY = 1024


class RateLimiter:
    """Sliding-window counters, one deque of timestamps per key."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._hits: dict[Hashable, deque[float]] = {}
        self._clock = clock
        self._max_per = 0.0
        self._checks = 0

    def check(self, key: Hashable, limit: int, per: float) -> float:
        """Record a hit; returns 0.0 if allowed, else seconds until a slot frees."""
        now = self._clock()
        self._max_per = max(self._max_per, per)
        self._checks += 1
        if self._checks >= _SWEEP_EVERY:
            self._checks = 0
            self._sweep(now)

        hits = self._hits.setdefault(key, deque())
        while hits and now - hits[0] >= per:
            hits.popleft()

        if len(hits) >= limit:
            return per - (now - hits[0])

        hits.append(now)
        return 0.0

    def _sweep(self, now: float) -> None:
        """Idle keys never get another check; drop them once fully expired."""
        stale = [
            key
            for key, hits in self._hits.items()
            if not hits or now - hits[-1] >= self._max_per
        ]
        for key in stale:
            del self._hits[key]

    async def enforce(self, spec: ThrottleSpec, event: Event) -> None:
        key = spec.key(event) if spec.key else self._default_key(spec, event)
        if key is None:
            return

        retry_after = self.check(key, spec.limit, spec.per)
        if retry_after <= 0:
            return

        if spec.on_limit is not None:
            await spec.on_limit(event, retry_after)
            raise _Drop()

        raise RateLimitedError(retry_after)

    @staticmethod
    def _default_key(spec: ThrottleSpec, event: Event) -> Hashable | None:
        user = getattr(event.update, "effective_user", None)
        if user is None:
            return None

        # the spec tells apart handlers that share a function name across modules
        return event.handler_name, id(spec), user.id


class _Drop(Exception):
    """Internal: handler skipped by a custom on_limit; swallowed by dispatch."""
