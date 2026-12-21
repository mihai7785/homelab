"""Loopback FastAPI dashboard. GET only; no authentication, so never expose it."""
from __future__ import annotations

from pathlib import Path
import threading
import time
from typing import Callable, Mapping

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .aggregate import collect
from .config import LOOPBACK_HOSTS, Settings
from .sources import Reader, make_readers

STATIC = Path(__file__).parent / "static"
SECURITY_HEADERS = {
    "Content-Security-Policy": ("default-src 'none'; script-src 'self'; style-src 'self'; "
                                "connect-src 'self'; img-src 'self'; base-uri 'none'; "
                                "form-action 'none'; frame-ancestors 'none'"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


class SnapshotCache:
    """One refresh at a time; callers within ``ttl`` share the last snapshot."""

    def __init__(self, refresh: Callable[[], dict], ttl: float):
        self._refresh, self._ttl = refresh, ttl
        self._lock = threading.Lock()
        self._value: dict | None = None
        self._until = 0.0

    def get(self) -> dict:
        with self._lock:
            if self._value is None or time.monotonic() >= self._until:
                self._value = self._refresh()
                self._until = time.monotonic() + self._ttl
            return self._value


def create_app(settings: Settings, readers: Mapping[str, Reader] | None = None) -> FastAPI:
    readers = dict(readers if readers is not None else make_readers(settings))
    cache = SnapshotCache(lambda: collect(readers, settings.refresh_deadline, settings.mode),
                          settings.cache_seconds)
    app = FastAPI(title="Homelab control-plane pilot", docs_url=None, redoc_url=None,
                  openapi_url=None)

    @app.middleware("http")
    async def security_headers(request, call_next):
        response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        return response

    # Added last so it runs first: rejects DNS-rebinding Host headers.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(LOOPBACK_HOSTS))
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC / "index.html", media_type="text/html")

    @app.get("/api/overview")
    def overview() -> JSONResponse:
        return JSONResponse(cache.get())

    @app.get("/api/healthz")
    def healthz() -> dict:
        # Process liveness only; says nothing about infrastructure health.
        return {"status": "alive", "mode": settings.mode}

    return app
