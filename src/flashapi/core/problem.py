"""Errors as problem documents (RFC 9457), the same ones the Spring version sends.

`code` is what clients decide on: its name never changes.
"""

from __future__ import annotations

import logging
import re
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
    "DUPLICATE_VALUE": 409, "REFERENCE_CONFLICT": 409, "DATA_CONFLICT": 409, "IDENTIFIER_REQUIRED": 400,
    "INTERNAL_ERROR": 500,
}


class FlashAPIError(Exception):
    """A refusal with a stable code. Out of a FlashAPI route it becomes a problem document."""

    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code, self.message, self.status, self.extra = code, message, _STATUS[code], extra


_CONFLICTS = {
    "DUPLICATE_VALUE": "This value already exists",
    "REFERENCE_CONFLICT": "Referenced record does not exist or is in use",
    "DATA_CONFLICT": "The database refuses this data",
}
# PostgreSQL says it with a state, MySQL with a number, SQLite with a sentence
_BY_CODE = {
    "23505": "DUPLICATE_VALUE", "23503": "REFERENCE_CONFLICT", "23001": "REFERENCE_CONFLICT",
    1062: "DUPLICATE_VALUE", 1216: "REFERENCE_CONFLICT", 1217: "REFERENCE_CONFLICT",
    1451: "REFERENCE_CONFLICT", 1452: "REFERENCE_CONFLICT",
}


def conflict(error: Exception, fields: set[str]) -> FlashAPIError | None:
    """What the database refused, or None when the error is something else. `fields` are the ones that may be named."""
    # by name: SQLAlchemy, Django and each driver have their own classes, and none is always installed
    names = {cls.__name__ for cls in type(error).__mro__}
    if not names & {"IntegrityError", "DataError"}:
        return None
    driver = getattr(error, "orig", None) or error.__cause__ or error
    text = str(driver)
    state = getattr(driver, "sqlstate", None) or getattr(driver, "pgcode", None)
    number = driver.args[0] if driver.args and isinstance(driver.args[0], int) else None
    code = _BY_CODE.get(state) or _BY_CODE.get(number)
    if code is None:
        if names & {"ProtectedError", "RestrictedError"} or "FOREIGN KEY" in text:
            code = "REFERENCE_CONFLICT"
        else:
            code = "DUPLICATE_VALUE" if "unique" in text.lower() or "duplicate" in text.lower() else "DATA_CONFLICT"
    if code == "DATA_CONFLICT":
        logging.getLogger("flashapi").warning("Data refused by the database", exc_info=error)
    extra = {}
    if code == "DUPLICATE_VALUE":
        # SQLite: "failed: teams.code, teams.year". PostgreSQL: "Key (code, year)=(a, 2026) already exists"
        key = re.search(r"\(([^()]*)\)=\(", text)
        columns = re.findall(r"\w+", key[1]) if key else re.findall(r"\.(\w+)", text) if "constraint failed:" in text else []
        if columns and set(columns) <= fields:
            extra["details"] = [{"field": column, "message": _CONFLICTS[code]} for column in columns]
    return FlashAPIError(code, _CONFLICTS[code], **extra)


def explain(error: Exception) -> FlashAPIError:
    """What the caller may know of an error, for the answers that report several of them."""
    if isinstance(error, FlashAPIError):
        return error
    # the cause stays in the server log, never in the answer
    logging.getLogger("flashapi").error("Unhandled error", exc_info=error)
    return FlashAPIError("INTERNAL_ERROR", "Internal server error")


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
