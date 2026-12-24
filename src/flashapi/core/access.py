"""The access rules of the models, applied the same way by every adapter and every route."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlsplit

from flashapi.core.schema import FlashAPIConfigError, ModelSchema
from flashapi.core.visibility import filter_response, response_fields
from flashapi.features.auth import check_access

MAX_BULK_ITEMS = 1000


def queryable_fields(schema: ModelSchema) -> set[str]:
    """Fields a client may search, filter and sort on: the ones it can see."""
    visible = response_fields(schema)
    return {f.name for f in schema.fields if f.name in visible and not f.primary_key}


def same_origin(origin: str | None, host: str | None, allowed: list[str] | None = None) -> bool:
    """Whether a WebSocket handshake comes from the site itself. Browsers always send Origin."""
    return not origin or origin in (allowed or []) or urlsplit(origin).netloc == host


def _is_public(access, operation: str) -> bool:
    return check_access("public", access, operation)


def _matches(record: dict, scope: dict) -> bool:
    return all(record.get(k) == v for k, v in scope.items())


class Access:
    def __init__(self, auth_backend=None, trusted_origins: list[str] | None = None) -> None:
        self.auth = auth_backend
        self.trusted_origins = trusted_origins
        self.schemas: dict[str, ModelSchema] = {}
        self.storages: dict[str, Any] = {}

    def register(self, schema: ModelSchema, storage) -> None:
        if schema.scope:
            if self.auth is None:
                msg = f'Model "{schema.name}" has a scope but no auth_backend: nothing could enforce it.'
                raise FlashAPIConfigError(msg)
            fields = []
            if schema.scope in ("tenant", "both"):
                fields.append(schema.tenant_field)
            if schema.scope in ("owner", "both"):
                fields.append(schema.owner_field)
            if not fields or not all(fields):
                msg = (
                    f'Model "{schema.name}": scope must be "tenant", "owner" or "both", '
                    "with the matching tenant_field / owner_field."
                )
                raise FlashAPIConfigError(msg)
        self.schemas[schema.plural] = schema
        self.storages[schema.plural] = storage

    def scope(self, user, role: str, schema: ModelSchema) -> dict | None:
        """The values a record must have for this user. {} means every record, None means none."""
        if not schema.scope or self.auth is None or role == "admin":
            return {}
        if user is None:
            return None
        values = {}
        if schema.scope in ("tenant", "both"):
            values[schema.tenant_field] = self.auth.get_tenant_id(user)
        if schema.scope in ("owner", "both"):
            values[schema.owner_field] = self.auth.get_owner_id(user)
        return None if any(v is None or v == "" for v in values.values()) else values

    def authorize(self, request, schema: ModelSchema, operation: str):
        """Returns (user, role, status). status is None when access is granted, else 401 or 403."""
        if self.auth is None:
            return None, "admin", None
        if operation in ("create", "update", "delete") and self._forged(request):
            return None, "public", 403
        if not schema.scope and _is_public(schema.access, operation):
            return None, "public", None
        user = self.auth.authenticate(request)
        if user is None:
            return None, "public", 401
        role = self.auth.get_role(user)
        return user, role, None if self._holds(user, role, schema, operation) else 403

    def _holds(self, user, role: str, schema: ModelSchema, operation: str) -> bool:
        try:
            permissions = set(self.auth.get_permissions(user))
        except Exception:
            logging.getLogger("flashapi").exception("get_permissions failed: access denied")
            return False
        return check_access(role, schema.access, operation, permissions) and self.scope(user, role, schema) is not None

    def may(self, user, schema: ModelSchema, operation: str) -> bool:
        """Whether a caller already identified (None: nobody) is allowed an operation."""
        if self.auth is None or (not schema.scope and _is_public(schema.access, operation)):
            return True
        return user is not None and self._holds(user, self.auth.get_role(user), schema, operation)

    def _forged(self, request) -> bool:
        """A write that carries cookies and comes from another site: CSRF."""
        headers = request.headers
        if not headers.get("cookie") or headers.get("authorization"):
            return False
        return not same_origin(headers.get("origin"), headers.get("host"), self.trusted_origins)

    def readable(self, user, role: str, schema: ModelSchema, item_id, lookup_field: str = "id"):
        """The record as stored if it exists and is in the scope of the user, else None."""
        record = self.storages[schema.plural].get(schema.plural, item_id, lookup_field=lookup_field)
        scope = self.scope(user, role, schema)
        if record is None or scope is None or not _matches(record, scope):
            return None
        return record

    def related(self, request, plural: str, item_id) -> dict | None:
        """A related record as the caller may see it: ?expand= must not open another door."""
        schema = self.schemas.get(plural)
        if schema is None:
            return None
        user, role, status = self.authorize(request, schema, "read")
        if status:
            return None
        record = self.readable(user, role, schema, item_id)
        return None if record is None else filter_response(record, schema)

    def expand(self, request, items: list[dict], wanted: str, expandable: dict[str, str]) -> list[dict]:
        """?expand=author,publisher: the related records next to each item. Each one is read once."""
        names = [n for n in dict.fromkeys(part.strip() for part in wanted.split(",")) if n in expandable]
        seen: dict = {}
        expanded = []
        for item in items:
            item = dict(item)
            for name in names:
                key = (expandable[name], item.get(f"{name}_id"))
                if key[1] is None:
                    continue
                if key not in seen:
                    seen[key] = self.related(request, *key)
                if seen[key]:
                    item[name] = seen[key]
            expanded.append(item)
        return expanded

    def references_allowed(self, user, role: str, schema: ModelSchema, data: dict) -> bool:
        """Whether the relations written point inside the scope of the user."""
        for f in schema.fields:
            target = self.schemas.get(f.relation.target_plural) if f.relation else None
            if target is None or not target.scope or data.get(f.name) is None:
                continue
            if self.scope(user, role, target) == {}:
                continue
            if self.readable(user, role, target, data[f.name]) is None:
                return False
        return True

    def writable_on_update(self, user, role: str, schema: ModelSchema, data: dict) -> dict:
        """An update does not move a record to another tenant or owner."""
        locked = set(self.scope(user, role, schema) or {})
        if schema.current_user_field and role != "admin":
            locked |= {schema.current_user_field, f"{schema.current_user_field}_id"}
        return {k: v for k, v in data.items() if k not in locked}

    def find_any(self, schema: ModelSchema, item_id, lookup_field: str = "id") -> dict | None:
        """Like storage.get, soft-deleted records included."""
        return self.storages[schema.plural].get_any(schema.plural, item_id, lookup_field=lookup_field)

    def may_restore(self, user, role: str, schema: ModelSchema, item_id, lookup_field: str):
        """The deleted record if it is in the scope of the user, else None."""
        record = self.find_any(schema, item_id, lookup_field)
        scope = self.scope(user, role, schema)
        if record is None or scope is None or not _matches(record, scope):
            return None
        return record

    def history(self, user, role: str, schema: ModelSchema, item_id, audit) -> list | None:
        """The audit entries of a record without hidden values, or None if it is out of reach."""
        record = self.find_any(schema, item_id, schema.lookup_field)
        scope = self.scope(user, role, schema)
        # A record deleted for good has no tenant any more: only unrestricted users see its history
        if scope is None or (scope and (record is None or not _matches(record, scope))):
            return None
        entity_id = item_id if record is None else record.get(schema.key, item_id)
        entries = audit.get_history(schema.name, entity_id)
        for entry in entries:
            if entry.get("changes"):
                entry["changes"] = filter_response(entry["changes"], schema)
        return entries

    def event(self, schema: ModelSchema, action: str, record: dict) -> dict:
        """The data of a real-time event, and who may receive it."""
        if action in ("DELETE", "RESTORE"):
            data = {"id": str(record.get(schema.key, ""))}
            if schema.lookup_field in response_fields(schema):
                data[schema.lookup_field] = data["id"] if schema.lookup_field == "id" else record.get(schema.lookup_field)
        else:
            data = filter_response(record, schema)

        def allow(connection) -> bool:
            if self.auth is None or (not schema.scope and _is_public(schema.access, "read")):
                return True
            user = getattr(connection, "user", None)
            if user is None:
                return False
            role = self.auth.get_role(user)
            try:
                permissions = set(self.auth.get_permissions(user))
            except Exception:
                return False
            scope = self.scope(user, role, schema)
            return (
                check_access(role, schema.access, "read", permissions)
                and scope is not None
                and _matches(record, scope)
            )

        return {"data": data, "allow": allow, "path": schema.plural}

    def dashboard_status(self, request) -> int | None:
        """None if the caller may read the metrics, else 401 or 403."""
        if self.auth is None:
            return None
        user = self.auth.authenticate(request)
        if user is None:
            return 401
        return None if self.auth.get_role(user) == "admin" else 403
