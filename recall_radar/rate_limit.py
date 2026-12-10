"""Per-IP rate limiting for the hosted (streamable-http) MCP transport.

A pure-ASGI middleware (deliberately NOT Starlette's ``BaseHTTPMiddleware``,
which buffers responses and can break SSE streaming) that enforces a
sliding-window request cap per client IP. This bounds the cost of a public
endpoint: a flood gets 429'd before it can rack up Cloud Run compute. The
Tavily enrichment path is never reachable from here anyway — it only runs
inside the nightly workflow.

Client IP resolution: by default the key is the socket peer address. Any
``X-Forwarded-For`` header is ignored, because on a direct connection every
value in it is chosen by the client. Only when ``trust_proxy`` is enabled
(the process sits behind a proxy that appends the real client IP, e.g. Cloud
Run's frontend) do we use the header: all header lines are joined in order and
the RIGHTMOST value, the one the proxy appended, is the key.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict, deque

from starlette.responses import JSONResponse


class RateLimitMiddleware:
    """Sliding-window per-IP rate limiter (pure ASGI)."""

    def __init__(
        self,
        app,
        max_requests: int = 60,
        window_seconds: int = 60,
        max_tracked_ips: int = 10_000,
        trust_proxy: bool = False,
    ) -> None:
        self.app = app
        self.trust_proxy = trust_proxy
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.max_tracked_ips = max_tracked_ips
        # ip -> deque of monotonic timestamps, LRU-ordered for bounded memory.
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = threading.Lock()

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        ip = self._client_ip(scope)
        if not self._allow(ip):
            response = JSONResponse(
                {
                    "error": "rate limit exceeded",
                    "retry_after_seconds": self.window_seconds,
                },
                status_code=429,
                headers={"Retry-After": str(self.window_seconds)},
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)

    def _client_ip(self, scope) -> str:
        client = scope.get("client")
        peer = client[0] if client else "unknown"
        if not self.trust_proxy:
            return peer
        parts: list[str] = []
        for name, value in scope.get("headers") or []:
            if name.lower() == b"x-forwarded-for":
                parts.extend(value.decode("latin-1").split(","))
        forwarded = [p.strip() for p in parts if p.strip()]
        # Rightmost value is the real client IP appended by the trusted proxy.
        return forwarded[-1] if forwarded else peer

    def _allow(self, ip: str) -> bool:
        now = time.monotonic()
        with self._lock:
            # Re-insert at the end so the OrderedDict stays LRU-ordered.
            q = self._hits.pop(ip, None)
            if q is None:
                while len(self._hits) >= self.max_tracked_ips:
                    self._hits.popitem(last=False)
                q = deque()
            self._hits[ip] = q

            # Drop timestamps outside the window.
            while q and now - q[0] > self.window_seconds:
                q.popleft()

            if len(q) >= self.max_requests:
                return False
            q.append(now)
            return True
