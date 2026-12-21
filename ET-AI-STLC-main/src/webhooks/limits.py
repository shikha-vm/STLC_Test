"""Bound webhook request volume and body allocation before provider parsing."""
from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable

from starlette.responses import JSONResponse
from src.security import positive_int


class WebhookLimitsMiddleware:
    def __init__(self, app, *, clock: Callable[[], float] = time.monotonic):
        self.app = app
        self.clock = clock
        self.max_body = positive_int("STLC_WEBHOOK_MAX_PAYLOAD_BYTES", 1048576)
        self.global_limit = positive_int("STLC_WEBHOOK_REQUESTS_PER_MINUTE", 120)
        self.source_limit = positive_int("STLC_WEBHOOK_REQUESTS_PER_SOURCE_PER_MINUTE", 60)
        self._sources: OrderedDict[str, tuple[float, float]] = OrderedDict()
        self._global = (float(self.global_limit), clock())

    def _take(self, bucket: tuple[float, float], limit: int, now: float):
        tokens, updated = bucket
        tokens = min(float(limit), tokens + max(0.0, now - updated) * limit / 60)
        return tokens >= 1, (tokens - 1 if tokens >= 1 else tokens, now)

    async def __call__(self, scope, receive, send):
        limited_path = (scope.get("path", "").startswith("/webhooks/")
                        or scope.get("path") == "/auth/azure-devops/token")
        if scope["type"] != "http" or scope.get("method") != "POST" or not limited_path:
            return await self.app(scope, receive, send)
        now = self.clock()
        allowed, self._global = self._take(self._global, self.global_limit, now)
        peer = (scope.get("client") or ("unknown", 0))[0]
        bucket = self._sources.pop(peer, (float(self.source_limit), now))
        source_allowed, bucket = self._take(bucket, self.source_limit, now)
        self._sources[peer] = bucket
        if len(self._sources) > 1024:
            self._sources.popitem(last=False)
        if not allowed or not source_allowed:
            return await JSONResponse({"status": "rate_limited"}, status_code=429, headers={"Retry-After": "60"})(scope, receive, send)

        # Count actual chunks, not only Content-Length, which is optional/untrusted.
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > self.max_body:
                return await JSONResponse({"status": "payload_too_large"}, status_code=413)(scope, receive, send)
            body.extend(chunk)
            if not message.get("more_body", False):
                break
        delivered = False

        async def bounded_receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        return await self.app(scope, bounded_receive, send)
