"""Tenant resolution from the ``X-Tenant-Id`` header.

Every request runs under exactly one tenant. The header is validated and stored
in a context variable so route handlers and storage helpers can read it without
threading a parameter through every signature.
"""

from __future__ import annotations

import re
from contextvars import ContextVar

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

TENANT_HEADER = "X-Tenant-Id"
DEFAULT_TENANT = "demo"
TENANT_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{1,39}$")

_current: ContextVar[str] = ContextVar("tenant", default=DEFAULT_TENANT)


def current_tenant() -> str:
    return _current.get()


def valid_tenant(value: str) -> bool:
    return bool(TENANT_PATTERN.match(value))


class TenantMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        header = request.headers.get(TENANT_HEADER)
        if header is None:
            raw = DEFAULT_TENANT
        else:
            raw = header.strip().lower()
            if not valid_tenant(raw):
                return JSONResponse({"detail": "شناسه‌ی فروشگاه نامعتبر است"}, status_code=400)
        token = _current.set(raw)
        try:
            response = await call_next(request)
        finally:
            _current.reset(token)
        response.headers[TENANT_HEADER] = raw
        return response
