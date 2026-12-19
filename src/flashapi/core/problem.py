"""Errors as problem documents (RFC 9457), the same ones the Spring version sends.

`code` is what clients decide on: its name never changes.
"""

from __future__ import annotations

import uuid
from http import HTTPStatus

MEDIA_TYPE = "application/problem+json"

_BY_STATUS = {
    400: "INVALID_REQUEST", 401: "AUTHENTICATION_REQUIRED", 403: "ACCESS_DENIED", 404: "NOT_FOUND",
    405: "OPERATION_NOT_ALLOWED", 409: "IDEMPOTENCY_IN_PROGRESS", 413: "TOO_MANY_ITEMS",
    422: "IDEMPOTENCY_CONFLICT", 429: "RATE_LIMITED",
}


def correlation_id(headers) -> str:
    """The id the caller gave the request, else a new one: it finds the request in the logs."""
    return headers.get("x-request-id") or headers.get("x-correlation-id") or uuid.uuid4().hex


def problem(detail: str, status: int, code: str | None = None, *, instance: str = "", headers=None, **extra) -> dict:
    code = code or _BY_STATUS.get(status, "INTERNAL_ERROR" if status >= 500 else "INVALID_REQUEST")
    return {
        "type": "about:blank",
        "title": HTTPStatus(status).phrase,
        "status": status,
        "detail": detail,
        "instance": instance,
        "code": code,
        "correlationId": correlation_id(headers or {}),
        "error": detail,  # same text as detail, for clients written before problem documents
        **extra,
    }
