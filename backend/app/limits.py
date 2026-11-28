import os
import threading
import time
from collections import deque

from fastapi import Request

MAX_TRACKED_CLIENTS = 10_000
TRUSTED_PROXY_HOPS = int(os.environ.get("TRUSTED_PROXY_HOPS", "1"))


class RateLimiter:
    """Sliding-window limiter keyed by client. Returns seconds to wait when the client is over the limit."""

    def __init__(self, max_requests: int, window_seconds: float) -> None:
        self._max_requests = max_requests
        self._window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self._max_requests > 0

    def retry_after(self, client: str) -> int:
        if not self.enabled:
            return 0
        now = time.monotonic()
        with self._lock:
            if len(self._hits) > MAX_TRACKED_CLIENTS:
                self._drop_idle(now)
            hits = self._hits.setdefault(client, deque())
            while hits and now - hits[0] >= self._window_seconds:
                hits.popleft()
            if len(hits) >= self._max_requests:
                return max(1, int(self._window_seconds - (now - hits[0])) + 1)
            hits.append(now)
            return 0

    def _drop_idle(self, now: float) -> None:
        idle = [client for client, hits in self._hits.items() if not hits or now - hits[-1] >= self._window_seconds]
        for client in idle:
            del self._hits[client]


def client_key(request: Request) -> str:
    """Hops are counted from the right: those entries were appended by our own proxies, so a caller cannot forge them."""
    forwarded = [part.strip() for part in request.headers.get("x-forwarded-for", "").split(",") if part.strip()]
    if TRUSTED_PROXY_HOPS > 0 and len(forwarded) >= TRUSTED_PROXY_HOPS:
        return forwarded[-TRUSTED_PROXY_HOPS]
    return request.client.host if request.client else "unknown"
