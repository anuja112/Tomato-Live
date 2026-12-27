import time
from collections import defaultdict, deque

from fastapi import Request
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.errors import error_body

_hits: dict[str, deque[float]] = defaultdict(deque)
EXEMPT_PREFIXES = ("/docs", "/openapi.json", "/health", "/api/payments/webhook")


def _key(request: Request) -> str:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return "tok:" + auth.split(" ", 1)[1][-24:]
    client = request.client.host if request.client else "unknown"
    return "ip:" + client


async def rate_limit_middleware(request: Request, call_next):
    settings = get_settings()
    path = request.url.path
    if not settings.rate_limit_enabled or path.startswith(EXEMPT_PREFIXES) or path == "/":
        return await call_next(request)
    now = time.time()
    window = _hits[_key(request)]
    while window and now - window[0] > 60:
        window.popleft()
    if len(window) >= settings.rate_limit_per_minute:
        return JSONResponse(
            status_code=429,
            content=error_body("RATE_LIMITED", "Too many requests"),
            headers={"Retry-After": "60"},
        )
    window.append(now)
    return await call_next(request)
