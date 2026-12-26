"""Process-level async token bucket rate limiter for Jushuitan Open API calls."""

import asyncio
import time


class AsyncTokenBucket:
    """Async token bucket rate limiter supporting burst capacity and concurrent callers."""

    def __init__(self, rate_per_second: float = 4.0, capacity: float | None = None) -> None:
        if rate_per_second <= 0:
            raise ValueError("rate_per_second must be greater than 0")

        resolved_capacity = max(1.0, rate_per_second) if capacity is None else float(capacity)
        if resolved_capacity <= 0:
            raise ValueError("capacity must be greater than 0")

        self._rate_per_second = float(rate_per_second)
        self._capacity = resolved_capacity
        self._tokens = resolved_capacity
        self._last_refill = time.monotonic()
        self._lock = asyncio.Lock()

    @property
    def rate_per_second(self) -> float:
        return self._rate_per_second

    @property
    def capacity(self) -> float:
        return self._capacity

    async def acquire(self, tokens: float = 1.0) -> None:
        """Acquire ``tokens`` from the bucket, waiting asynchronously until available."""
        if tokens <= 0:
            raise ValueError("tokens must be greater than 0")
        if tokens > self._capacity:
            raise ValueError("tokens cannot exceed bucket capacity")

        while True:
            async with self._lock:
                now = time.monotonic()
                elapsed = now - self._last_refill
                if elapsed > 0:
                    self._tokens = min(
                        self._capacity,
                        self._tokens + elapsed * self._rate_per_second,
                    )
                    self._last_refill = now

                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return

                wait_seconds = (tokens - self._tokens) / self._rate_per_second

            await asyncio.sleep(wait_seconds)
