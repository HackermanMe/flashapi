"""Errors as problem documents (RFC 9457), the same ones the Spring version sends.

`code` is what clients decide on: its name never changes.
"""

from __future__ import annotations

import uuid
from http import HTTPStatus
from typing import Any

MEDIA_TYPE = "application/problem+json"

_BY_STATUS = {
    400: "INVALID_REQUEST", 401: "AUTHENTICATION_REQUIRED", 403: "ACCESS_DENIED", 404: "NOT_FOUND",
    405: "OPERATION_NOT_ALLOWED", 409: "IDEMPOTENCY_IN_PROGRESS", 413: "TOO_MANY_ITEMS",
    422: "IDEMPOTENCY_CONFLICT", 429: "RATE_LIMITED",
}


_STATUS = {
    "AUTHENTICATION_REQUIRED": 401, "ACCESS_DENIED": 403, "NOT_FOUND": 404, "UNKNOWN_REFERENCE": 400,
    "VALIDATION_FAILED": 400, "UNKNOWN_FILTER": 400, "UNSUPPORTED_SORT": 400, "INVALID_PARAMETER": 400,
    "INVALID_NUMBER": 400, "INVALID_BOOLEAN": 400, "INVALID_DATE": 400, "INVALID_TIME": 400,
    "INVALID_DATE_TIME": 400, "INVALID_VALUE": 400, "FORMAT_UNAVAILABLE": 400,
    "OPERATION_NOT_ALLOWED": 405, "APPROVAL_INVALID": 400, "CONCURRENT_UPDATE": 409, "BODY_TOO_LARGE": 413,
}


class FlashAPIError(Exception):
    """A refusal with a stable code. Out of a FlashAPI route it becomes a problem document."""

    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code, self.message, self.status, self.extra = code, message, _STATUS[code], extra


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
