"""Simple global cooldown rate limiter for the public dashboard 'Run now' button."""

import math
import time
from collections.abc import Callable


class CooldownRateLimiter:
    """Allow at most one action per cooldown window.

    Uses a global key rather than client IP headers so callers cannot bypass the limit
    by spoofing X-Forwarded-For on a single-service free-tier deployment.
    """

    def __init__(
        self,
        cooldown_seconds: float = 120.0,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cooldown = cooldown_seconds
        self._clock = clock
        self._last_allowed: float | None = None

    def try_acquire(self) -> tuple[bool, int]:
        """Attempt to consume the slot.

        Returns `(allowed, retry_after_seconds)`.
        """
        now = self._clock()
        if self._last_allowed is not None:
            elapsed = now - self._last_allowed
            if elapsed < self._cooldown:
                remaining = max(1, math.ceil(self._cooldown - elapsed))
                return False, remaining

        self._last_allowed = now
        return True, 0
