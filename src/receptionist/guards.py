"""Request guards for the HTTP API: a per-client rate limit and the bearer token check."""

from __future__ import annotations

import hmac
import math
import threading

from pydantic import SecretStr
from starlette.requests import Request

WINDOW_SECONDS = 60.0


class RateLimiter:
    """Fixed 60-second window per client key, kept in memory (the service runs one replica)."""

    def __init__(self, limit_per_minute: int) -> None:
        self._limit = limit_per_minute
        self._windows: dict[str, tuple[float, int]] = {}
        # Sync routes run on the threadpool, so concurrent requests share this state.
        self._lock = threading.Lock()

    def allow(self, key: str, now: float) -> bool:
        with self._lock:
            self._prune_expired(now)
            start, count = self._windows.get(key, (now, 0))
            if now - start >= WINDOW_SECONDS:
                start, count = now, 0
            if count >= self._limit:
                self._windows[key] = (start, count)
                return False
            self._windows[key] = (start, count + 1)
            return True

    def retry_after(self, key: str, now: float) -> int:
        with self._lock:
            start, _ = self._windows.get(key, (now, 0))
        return max(1, math.ceil(start + WINDOW_SECONDS - now))

    def _prune_expired(self, now: float) -> None:
        if len(self._windows) > 1024:
            expired = [
                k for k, (start, _) in self._windows.items() if now - start >= WINDOW_SECONDS
            ]
            for k in expired:
                self._windows.pop(k, None)


def bearer_matches(header: str, secret: SecretStr) -> bool:
    """Whether an Authorization header carries `secret` as its bearer token."""
    expected = secret.get_secret_value()
    if not expected.strip():
        return False  # fail closed: an empty secret must never match an empty token
    scheme, _, token = header.partition(" ")
    return scheme.lower() == "bearer" and hmac.compare_digest(token.encode(), expected.encode())


def client_key(request: Request, trusted_proxy_hops: int) -> str:
    """Rate-limit key: the client IP as seen by the outermost trusted proxy.

    Each trusted proxy appends the address it received the request from, so the entry
    ``trusted_proxy_hops`` from the right is the real client; anything further left is
    client-supplied and ignored.
    """
    peer = request.client.host if request.client else "unknown"
    if trusted_proxy_hops <= 0:
        return peer
    hops = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
    if len(hops) < trusted_proxy_hops:
        return peer
    return hops[-trusted_proxy_hops]
