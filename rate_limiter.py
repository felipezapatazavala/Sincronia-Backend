import os
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Optional

from fastapi import HTTPException, Request

MAX_BUCKETS = 10000


@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    limit: int
    remaining: int
    retry_after: int
    reset_seconds: int


class SlidingWindowRateLimiter:
    """Rate limiter en memoria por ventana deslizante con poda automática."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}
        self._last_gc = 0.0

    def _prune_stale(self, now: float) -> None:
        if now - self._last_gc < 60 and len(self._buckets) < MAX_BUCKETS:
            return
        stale_keys = [k for k, q in self._buckets.items() if not q or now - q[-1] > 3600]
        for k in stale_keys:
            self._buckets.pop(k, None)
        while len(self._buckets) > MAX_BUCKETS:
            oldest_key = min(self._buckets, key=lambda k: self._buckets[k][-1] if self._buckets[k] else 0.0)
            self._buckets.pop(oldest_key, None)
        self._last_gc = now

    def check(self, bucket: str, limit: int, window_seconds: int) -> RateLimitResult:
        now = self._clock()
        cutoff = now - window_seconds
        with self._lock:
            self._prune_stale(now)
            q = self._buckets.setdefault(bucket, deque())
            while q and q[0] <= cutoff:
                q.popleft()

            if len(q) >= limit:
                retry_after = max(1, int(q[0] + window_seconds - now) + 1)
                return RateLimitResult(
                    allowed=False,
                    limit=limit,
                    remaining=0,
                    retry_after=retry_after,
                    reset_seconds=retry_after,
                )

            q.append(now)
            remaining = max(0, limit - len(q))
            reset_seconds = max(1, int(q[0] + window_seconds - now) + 1)
            return RateLimitResult(
                allowed=True,
                limit=limit,
                remaining=remaining,
                retry_after=0,
                reset_seconds=reset_seconds,
            )

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


class SIIAuthLockoutTracker:
    """Protege al RUT del profesional contra bloqueo por intentos fallidos repetidos en sii.cl."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._failures: dict[str, deque[float]] = {}
        self._locked_until: dict[str, float] = {}

    def check_blocked(self, rut_emisor: str) -> Optional[int]:
        now = self._clock()
        key = rut_emisor.strip()
        if not key:
            return None
        with self._lock:
            until = self._locked_until.get(key)
            if until is None:
                return None
            if until <= now:
                self._locked_until.pop(key, None)
                self._failures.pop(key, None)
                return None
            return max(1, int(until - now) + 1)

    def record_failure(
        self,
        rut_emisor: str,
        max_failures: int = 3,
        window_seconds: int = 900,
        lockout_seconds: int = 300,
    ) -> None:
        now = self._clock()
        key = rut_emisor.strip()
        if not key:
            return
        cutoff = now - window_seconds
        with self._lock:
            q = self._failures.setdefault(key, deque())
            while q and q[0] <= cutoff:
                q.popleft()
            q.append(now)
            if len(q) >= max_failures:
                self._locked_until[key] = now + lockout_seconds

    def record_success(self, rut_emisor: str) -> None:
        key = rut_emisor.strip()
        if not key:
            return
        with self._lock:
            self._failures.pop(key, None)
            self._locked_until.pop(key, None)

    def reset(self) -> None:
        with self._lock:
            self._failures.clear()
            self._locked_until.clear()


def extraer_ip_cliente(request: Request) -> str:
    """Obtiene la IP real detrás de Railway/Cloudflare si TRUST_PROXY_HEADERS está habilitado."""
    trust_proxy = os.getenv("TRUST_PROXY_HEADERS", "true").strip().lower() == "true"
    if trust_proxy:
        cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
        if cf_ip:
            return cf_ip[:64]
        xff = (request.headers.get("x-forwarded-for") or "").strip()
        if xff:
            return xff.split(",")[0].strip()[:64]
    if request.client and request.client.host:
        return request.client.host[:64]
    return "unknown"


def headers_rate_limit(result: RateLimitResult) -> dict[str, str]:
    headers = {
        "X-RateLimit-Limit": str(result.limit),
        "X-RateLimit-Remaining": str(result.remaining),
        "X-RateLimit-Reset": str(result.reset_seconds),
    }
    if not result.allowed:
        headers["Retry-After"] = str(result.retry_after)
    return headers


def exigir_rate_limit(
    limiter: SlidingWindowRateLimiter,
    bucket: str,
    limit: int,
    window_seconds: int,
    mensaje: str = "Demasiadas solicitudes seguidas. Espera unos segundos antes de volver a intentar.",
) -> RateLimitResult:
    res = limiter.check(bucket=bucket, limit=limit, window_seconds=window_seconds)
    if not res.allowed:
        raise HTTPException(
            status_code=429,
            detail=f"{mensaje} (Intenta en {res.retry_after} s).",
            headers=headers_rate_limit(res),
        )
    return res
