"""Per-caller rate limiting (token bucket) and a global daily report quota.

Each has an in-memory version (one process: local runs, tests) and a Redis version
(shared by every instance). Redis keeps the state in one place, so the limits still
hold when Cloud Run runs more than one instance.
"""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Protocol

from .observability import event


@dataclass(frozen=True)
class Decision:
    allowed: bool
    retry_after_s: float = 0.0  # when not allowed: seconds until the next token


class RateLimiter(Protocol):
    async def acquire(self, key: str) -> Decision: ...


class DailyQuota(Protocol):
    async def take(self) -> bool: ...


class InMemoryTokenBucket:
    """Token bucket: holds up to `capacity` tokens, refills `per_second` tokens a second.

    A request takes one token. A burst of `capacity` requests is allowed, then requests
    are allowed at the refill rate.
    """

    def __init__(self, capacity: float, per_second: float, clock: Callable[[], float] = time.monotonic):
        self.capacity, self.per_second, self.clock = capacity, per_second, clock
        self._buckets: dict[str, tuple[float, float]] = {}  # key -> (tokens, last refill time)

    async def acquire(self, key: str) -> Decision:
        now = self.clock()
        tokens, ts = self._buckets.get(key, (self.capacity, now))
        tokens = min(self.capacity, tokens + (now - ts) * self.per_second)
        if tokens >= 1:
            self._buckets[key] = (tokens - 1, now)
            return Decision(True)
        self._buckets[key] = (tokens, now)
        return Decision(False, (1 - tokens) / self.per_second)


# Refill and take run in one script, so two instances can't both spend the last token.
# The time comes from Redis (TIME), not from each instance's clock, so clock differences
# between instances don't change the refill.
_TOKEN_BUCKET_LUA = """
local capacity = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local data = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(data[1])
local ts = tonumber(data[2])
if tokens == nil then
  tokens = capacity
  ts = now
end
tokens = math.min(capacity, tokens + (now - ts) * rate)
local allowed = 0
local retry = 0
if tokens >= 1 then
  tokens = tokens - 1
  allowed = 1
else
  retry = (1 - tokens) / rate
end
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', tostring(now))
redis.call('EXPIRE', KEYS[1], math.ceil(capacity / rate) + 60)
return {allowed, tostring(retry)}
"""


class RedisTokenBucket:
    def __init__(self, redis, capacity: float, per_second: float, prefix: str = "ras:rl:"):
        self.redis, self.capacity, self.per_second, self.prefix = redis, capacity, per_second, prefix
        self._script = redis.register_script(_TOKEN_BUCKET_LUA)

    async def acquire(self, key: str) -> Decision:
        try:
            allowed, retry = await self._script(keys=[self.prefix + key], args=[self.capacity, self.per_second])
        except Exception as exc:  # noqa: BLE001
            # Fail open: a Redis outage should not take the API down. The Anthropic
            # monthly spend limit still caps the cost, and the redis_error alert fires.
            event("redis_error", logging.WARNING, component="rate_limiter", error_type=type(exc).__name__)
            return Decision(True)
        return Decision(bool(int(allowed)), float(retry))


def _utc_day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class InMemoryDailyQuota:
    def __init__(self, limit: int, day: Callable[[], str] = _utc_day):
        self.limit, self.day = limit, day
        self._counts: dict[str, int] = {}

    async def take(self) -> bool:
        d = self.day()
        if self._counts.get(d, 0) >= self.limit:
            return False
        self._counts = {d: self._counts.get(d, 0) + 1}  # keep only today
        return True


class RedisDailyQuota:
    def __init__(self, redis, limit: int, prefix: str = "ras:quota:", day: Callable[[], str] = _utc_day):
        self.redis, self.limit, self.prefix, self.day = redis, limit, prefix, day

    async def take(self) -> bool:
        key = self.prefix + self.day()
        try:
            pipe = self.redis.pipeline(transaction=True)
            pipe.incr(key)
            pipe.expire(key, 2 * 86400)
            count, _ = await pipe.execute()
        except Exception as exc:  # noqa: BLE001
            event("redis_error", logging.WARNING, component="daily_quota", error_type=type(exc).__name__)
            return True
        if count > self.limit:
            # Over the limit: undo this increment so the count stays at the real number of reports.
            try:
                await self.redis.decr(key)
            except Exception:  # noqa: BLE001
                pass
            return False
        return True


def retry_after_header(seconds: float) -> str:
    return str(max(1, math.ceil(seconds)))
