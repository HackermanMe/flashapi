"""
Idempotency key support for FlashAPI.

Prevents duplicate operations (double-click, retry, network replay) by storing
request/response pairs keyed by a client-provided UUID.

HTTP Spec v1 compliant:
- Header: Idempotency-Key (UUID)
- Behavior: Same key + same request → replay stored response
- Conflict: Same key + different request → 422 Unprocessable Entity
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass
from typing import Any

from flashapi.core.problem import MEDIA_TYPE, problem

PENDING = 0  # response_status of a request that has not answered yet
TTL_SECONDS = 86400
_UNSAFE_METHODS = ("POST", "PUT", "PATCH", "DELETE")


@dataclass
class IdempotencyRecord:
    """Stored idempotency record."""

    key: str
    method: str
    path: str
    body_hash: str
    response_status: int
    response_body: str
    response_headers: dict[str, str]
    created_at: float


class IdempotencyStore:
    """Abstract storage interface for idempotency records."""

    def get(self, key: str) -> IdempotencyRecord | None:
        """Retrieve stored record by key."""
        raise NotImplementedError

    def store(
        self,
        key: str,
        method: str,
        path: str,
        body_hash: str,
        response_status: int,
        response_body: str,
        response_headers: dict[str, str],
    ) -> None:
        """Store a new idempotency record."""
        raise NotImplementedError

    def cleanup_expired(self, max_age_seconds: int = 86400) -> int:
        """Remove records older than max_age_seconds. Returns count deleted."""
        raise NotImplementedError

    def reserve(self, key: str, method: str, path: str, body_hash: str) -> IdempotencyRecord | None:
        """Claim a key before the request runs. Returns the record already there, if any.

        Not atomic here: a store shared between processes must override it.
        """
        existing = self.get(key)
        if existing is None:
            self.store(key, method, path, body_hash, PENDING, "", {})
        return existing

    def release(self, key: str) -> None:
        """Forget a key whose request failed, so that it can be sent again."""
        raise NotImplementedError


class InMemoryIdempotencyStore(IdempotencyStore):
    """In-memory idempotency store (for development/testing)."""

    def __init__(self):
        self._store: dict[str, IdempotencyRecord] = {}
        self._lock = threading.Lock()

    def reserve(self, key: str, method: str, path: str, body_hash: str) -> IdempotencyRecord | None:
        with self._lock:
            return super().reserve(key, method, path, body_hash)

    def release(self, key: str) -> None:
        self._store.pop(key, None)

    def get(self, key: str) -> IdempotencyRecord | None:
        return self._store.get(key)

    def store(
        self,
        key: str,
        method: str,
        path: str,
        body_hash: str,
        response_status: int,
        response_body: str,
        response_headers: dict[str, str],
    ) -> None:
        self._store[key] = IdempotencyRecord(
            key=key,
            method=method,
            path=path,
            body_hash=body_hash,
            response_status=response_status,
            response_body=response_body,
            response_headers=response_headers,
            created_at=time.time(),
        )

    def cleanup_expired(self, max_age_seconds: int = 86400) -> int:
        now = time.time()
        expired_keys = [
            k for k, v in self._store.items() if now - v.created_at > max_age_seconds
        ]
        for key in expired_keys:
            del self._store[key]
        return len(expired_keys)


class SQLiteIdempotencyStore(IdempotencyStore):
    """SQLite-based idempotency store (production-ready for single-instance)."""

    def __init__(self, db_path: str = ":memory:"):
        import sqlite3

        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_table()

    def reserve(self, key: str, method: str, path: str, body_hash: str) -> IdempotencyRecord | None:
        cursor = self._conn.execute(
            "INSERT OR IGNORE INTO idempotency_keys VALUES (?, ?, ?, ?, ?, '', '{}', ?)",
            (key, method, path, body_hash, PENDING, time.time()),
        )
        self._conn.commit()
        return None if cursor.rowcount else self.get(key)

    def release(self, key: str) -> None:
        self._conn.execute("DELETE FROM idempotency_keys WHERE key = ?", (key,))
        self._conn.commit()

    def _init_table(self):
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS idempotency_keys (
                key TEXT PRIMARY KEY,
                method TEXT NOT NULL,
                path TEXT NOT NULL,
                body_hash TEXT NOT NULL,
                response_status INTEGER NOT NULL,
                response_body TEXT NOT NULL,
                response_headers TEXT NOT NULL,
                created_at REAL NOT NULL
            )
        """)
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_created_at ON idempotency_keys(created_at)"
        )
        self._conn.commit()

    def get(self, key: str) -> IdempotencyRecord | None:
        row = self._conn.execute(
            "SELECT * FROM idempotency_keys WHERE key = ?", (key,)
        ).fetchone()
        if row is None:
            return None
        return IdempotencyRecord(
            key=row["key"],
            method=row["method"],
            path=row["path"],
            body_hash=row["body_hash"],
            response_status=row["response_status"],
            response_body=row["response_body"],
            response_headers=json.loads(row["response_headers"]),
            created_at=row["created_at"],
        )

    def store(
        self,
        key: str,
        method: str,
        path: str,
        body_hash: str,
        response_status: int,
        response_body: str,
        response_headers: dict[str, str],
    ) -> None:
        self._conn.execute(
            """
            INSERT OR REPLACE INTO idempotency_keys
            (key, method, path, body_hash, response_status, response_body, response_headers, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                key,
                method,
                path,
                body_hash,
                response_status,
                response_body,
                json.dumps(response_headers),
                time.time(),
            ),
        )
        self._conn.commit()

    def cleanup_expired(self, max_age_seconds: int = 86400) -> int:
        cutoff = time.time() - max_age_seconds
        cursor = self._conn.execute(
            "DELETE FROM idempotency_keys WHERE created_at < ?", (cutoff,)
        )
        self._conn.commit()
        return cursor.rowcount


def compute_body_hash(body: bytes | str) -> str:
    """Compute SHA-256 hash of request body for comparison."""
    if isinstance(body, str):
        body = body.encode("utf-8")
    return hashlib.sha256(body).hexdigest()


def check_idempotency_conflict(
    stored: IdempotencyRecord, method: str, path: str, body_hash: str
) -> bool:
    """Check if request conflicts with stored record (same key, different request)."""
    return (
        stored.method != method or stored.path != path or stored.body_hash != body_hash
    )


class Idempotency:
    """Idempotency-Key handling: begin() before the request runs, finish() once it has answered."""

    def __init__(self, store: IdempotencyStore | None = None, auth_backend=None) -> None:
        self.store = store or get_idempotency_store() or InMemoryIdempotencyStore()
        self.auth = auth_backend

    @classmethod
    def from_option(cls, option, auth_backend=None) -> Idempotency | None:
        """The adapters' `idempotency` argument: False, True or a store."""
        if not option:
            return None
        return cls(option if isinstance(option, IdempotencyStore) else None, auth_backend)

    def applies(self, method: str, headers) -> bool:
        content_type = (headers.get("content-type") or "").lower()
        return (
            method in _UNSAFE_METHODS
            and bool(headers.get("idempotency-key"))
            and not content_type.startswith(("multipart/", "application/x-www-form-urlencoded"))
        )

    def begin(self, request, method: str, path: str, body: bytes) -> tuple[tuple | None, tuple | None]:
        """Returns (answer, ticket).

        answer is (status, body, headers) to send instead of running the request, else None.
        ticket goes to finish() once the request has run.
        """
        key = self._scoped_key(request, request.headers.get("idempotency-key"))
        body_hash = compute_body_hash(body)
        stored = self.store.reserve(key, method, path, body_hash)
        if stored is not None and time.time() - stored.created_at > TTL_SECONDS:
            self.store.release(key)
            stored = self.store.reserve(key, method, path, body_hash)
        if stored is None:
            return None, (key, method, path, body_hash)
        if check_idempotency_conflict(stored, method, path, body_hash):
            return _problem(request, path, 422, "Idempotency key reused with a different request", "IDEMPOTENCY_CONFLICT"), None
        if stored.response_status == PENDING:
            return _problem(request, path, 409, "A request with this Idempotency-Key is still running", "IDEMPOTENCY_IN_PROGRESS"), None
        headers = {**stored.response_headers, "Idempotency-Replay": "true"}
        return (stored.response_status, stored.response_body, headers), None

    def finish(self, ticket: tuple, status: int, body: str, content_type: str | None = None) -> None:
        key, method, path, body_hash = ticket
        if not 200 <= status < 300:
            self.store.release(key)
            return
        headers = {"Content-Type": content_type} if content_type else {}
        self.store.store(key, method, path, body_hash, status, body, headers)

    def _scoped_key(self, request, raw_key: str) -> str:
        """A key only means something for the user and tenant that sent it."""
        user = self.auth.authenticate(request) if self.auth else None
        if user is None:
            sender = [request.headers.get("authorization"), request.headers.get("cookie")]
        else:
            sender = [
                self.auth.get_owner_id(user),
                self.auth.get_user_identifier(user),
                self.auth.get_tenant_id(user),
            ]
        return compute_body_hash(json.dumps([raw_key, user is None, *map(str, sender)]))


def _problem(request, path: str, status: int, message: str, code: str) -> tuple[int, str, dict[str, str]]:
    body = problem(message, status, code, instance=path.split("?")[0], headers=request.headers)
    return status, json.dumps(body), {"Content-Type": MEDIA_TYPE}


class IdempotencyMiddleware:
    """
    Idempotency middleware for FlashAPI.

    Usage (Django):
        from flashapi.features.idempotency import IdempotencyMiddleware, SQLiteIdempotencyStore

        # In settings.py MIDDLEWARE
        MIDDLEWARE = [
            'flashapi.features.idempotency.DjangoIdempotencyMiddleware',
            ...
        ]

        # Register store globally
        from flashapi.features.idempotency import register_idempotency_store
        register_idempotency_store(SQLiteIdempotencyStore('idempotency.db'))
    """

    def __init__(self, store: IdempotencyStore | None = None):
        self.store = store or InMemoryIdempotencyStore()

    def process_request(
        self, method: str, path: str, headers: dict[str, str], body: bytes | str
    ) -> tuple[bool, Any]:
        """
        Process request for idempotency.

        Returns:
            (is_replay, response_or_none):
                - If is_replay=True, response_or_none contains the stored response to replay
                - If is_replay=False, response_or_none is None (continue normal processing)
                - If is_replay=False but response_or_none is dict, it's a 422 conflict error
        """
        # Only apply to POST/PUT/DELETE
        if method not in ("POST", "PUT", "DELETE"):
            return False, None

        idempotency_key = headers.get("idempotency-key") or headers.get(
            "Idempotency-Key"
        )
        if not idempotency_key:
            return False, None

        # Validate UUID format (basic check)
        if len(idempotency_key) < 32:
            return False, {
                "error": "Invalid Idempotency-Key format (must be UUID)",
                "status": 400,
            }

        # Check if key exists
        stored = self.store.get(idempotency_key)
        if stored is None:
            return False, None

        # Check for conflict (same key, different request)
        body_hash = compute_body_hash(body)
        if check_idempotency_conflict(stored, method, path, body_hash):
            return False, {
                "error": {
                    "code": "IDEMPOTENCY_CONFLICT",
                    "message": "Idempotency key reused with different request",
                    "status": 422,
                },
                "status": 422,
            }

        # Replay stored response
        return True, {
            "status": stored.response_status,
            "body": stored.response_body,
            "headers": stored.response_headers,
            "replay": True,
        }

    def store_response(
        self,
        idempotency_key: str,
        method: str,
        path: str,
        body: bytes | str,
        response_status: int,
        response_body: str,
        response_headers: dict[str, str] | None = None,
    ) -> None:
        """Store response for future replay."""
        if method not in ("POST", "PUT", "DELETE"):
            return

        body_hash = compute_body_hash(body)
        self.store.store(
            key=idempotency_key,
            method=method,
            path=path,
            body_hash=body_hash,
            response_status=response_status,
            response_body=response_body,
            response_headers=response_headers or {},
        )


# Global store registry (for Django middleware)
_IDEMPOTENCY_STORE: IdempotencyStore | None = None


def register_idempotency_store(store: IdempotencyStore) -> None:
    """Register global idempotency store."""
    global _IDEMPOTENCY_STORE
    _IDEMPOTENCY_STORE = store


def get_idempotency_store() -> IdempotencyStore | None:
    """Get global idempotency store."""
    return _IDEMPOTENCY_STORE


def guard_django_view(view, idempotency: Idempotency):
    """Wrap a Django view so that a repeated write is executed once."""
    from functools import wraps

    from django.http import HttpResponse

    @wraps(view)  # keeps csrf_exempt
    def guarded(request, *args, **kwargs):
        if not idempotency.applies(request.method, request.headers):
            return view(request, *args, **kwargs)
        answer, ticket = idempotency.begin(request, request.method, request.get_full_path(), request.body)
        if answer:
            status, body, headers = answer
            response = HttpResponse(body, status=status)
            for name, value in headers.items():
                response[name] = value
            return response
        status, body, content_type = 500, "", None
        try:
            response = view(request, *args, **kwargs)
            if not response.streaming:
                status, body = response.status_code, response.content.decode("utf-8", "replace")
                content_type = response.get("Content-Type")
            return response
        finally:
            idempotency.finish(ticket, status, body, content_type)

    return guarded


class DjangoIdempotencyMiddleware:
    """Django middleware: idempotency for every view of the project."""

    def __init__(self, get_response):
        self._handle = guard_django_view(get_response, Idempotency())

    def __call__(self, request):
        return self._handle(request)
