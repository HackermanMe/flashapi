"""The generated behaviour, for the code of the application.

Write through FlashOperations from a custom route or a job and you get what the generated routes
give: audit, webhooks, real-time events, cache eviction, soft delete, and the tenant or owner scope
of the caller. It does not check permissions: on a route, that is up to you (or the auth backend).

`user` is the caller. Leave it out for a job: nothing is restricted. `data` has the form and the
limits of a request body (read-only fields are ignored); what only the application may write goes in `set`.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from functools import wraps
from typing import Any

from flashapi.core import stats as figures
from flashapi.core.access import Access
from flashapi.core.constraints import broken
from flashapi.core.effects import record_write
from flashapi.core.hooks import BoundHooks, Change, Hooks
from flashapi.core.listing import build_query, fetch
from flashapi.core.problem import FlashAPIError, conflict
from flashapi.core.response import create_list_response
from flashapi.core.schema import FlashAPIConfigError
from flashapi.core.visibility import filter_input, filter_response, missing_fields
from flashapi.features.pagination import MAX_SIZE


class Record(dict):
    """A record read or written by FlashOperations. A route that returns one shows it as the generated
    routes do, without its hidden and write-only fields. The application itself sees every field."""

    def __init__(self, data: dict, schema) -> None:
        super().__init__(data)
        self.schema = schema


@dataclass
class Page:
    items: list[dict]
    total: int
    page: int = 0
    size: int = 20


def _not_found(schema) -> FlashAPIError:
    return FlashAPIError("NOT_FOUND", f"{schema.name} not found")


class FlashOperations:
    def __init__(self, access: Access, *, audit=None, webhook=None, metrics=None, broadcast=None) -> None:
        self._access, self._audit, self._webhook, self._metrics = access, audit, webhook, metrics
        self._broadcast = broadcast or self._broadcast_now
        self._schemas: dict[Any, Any] = {}
        self._hooks = BoundHooks()

    def register(self, schema, model_class: type) -> None:
        self._schemas.update({model_class: schema, schema.plural: schema, schema.name: schema})

    def use(self, hooks: Hooks | None) -> None:
        """Once every model is registered: a hook for an unknown one is refused."""
        if hooks is not None:
            self._hooks = hooks.bind(self._schemas.get)

    @property
    def audited(self) -> bool:
        return self._audit is not None

    # -- reads -------------------------------------------------------------

    def find(self, entity, id, *, user=None) -> dict | None:
        schema, role = self._resolve(entity, user)
        record = self._access.readable(user, role, schema, id, schema.lookup_field)
        return None if record is None else Record(record, schema)

    def list(self, entity, *, user=None, page: int = 0, size: int = 20, filters: dict | None = None,
             sort: str | None = None, search: str | None = None, deleted: bool = False) -> Page:
        schema, role = self._resolve(entity, user)
        scope = self._access.scope(user, role, schema)
        params = {k: str(v) for k, v in (filters or {}).items()}
        page, size = max(0, page), min(max(1, size), MAX_SIZE)
        query = build_query(
            schema, {**params, "sort": sort, "search": search}, scope=scope, page=page, size=size,
            only_deleted=deleted and schema.soft_delete,
        )
        page_items, total = ([], 0) if scope is None else fetch(self._access.storages[schema.plural], schema, query)
        return Page([Record(i, schema) for i in page_items], total, page, size)

    def stats(self, entity, *, user=None, group_by: str | None = None, metrics: list[str] | None = None,
              filters: dict | None = None, search: str | None = None, sort: str | None = None,
              size: int = figures.DEFAULT_GROUPS, deleted: bool = False) -> dict:
        """How many records match, and their figures: metrics=["sum:total"], group_by="status" or "created_at:month"."""
        schema, role = self._resolve(entity, user)
        scope = self._access.scope(user, role, schema)
        params = {k: str(v) for k, v in (filters or {}).items()}
        plan = figures.plan(schema, {
            **params, "search": search, "groupBy": group_by, "metrics": ",".join(metrics or ()), "sort": sort,
            "size": size, "deleted": deleted,
        }, scope=scope)
        if scope is None:
            return {"data": [], "meta": {"total": 0, "truncated": False}}
        return figures.stats(self._access.storages[schema.plural], schema, plan)

    def history(self, entity, id, *, user=None) -> list[dict]:
        schema, role = self._resolve(entity, user)
        entries = None if self._audit is None else self._access.history(user, role, schema, id, self._audit)
        if entries is None:
            raise _not_found(schema)
        return entries

    # -- writes ------------------------------------------------------------

    def create(self, entity, data: dict, *, user=None, set: dict | None = None) -> dict:
        schema, data = self._prepare(entity, data, user, set)
        self._audit_ready(schema)
        with self._storing(schema):
            item = self._access.storages[schema.plural].create(schema.plural, data)
        self._done("CREATE", schema, item, user)
        return Record(item, schema)

    def check_create(self, entity, data: dict, *, user=None, set: dict | None = None) -> None:
        """Everything create() checks, without writing: the same refusals, nothing stored."""
        self._prepare(entity, data, user, set, dry_run=True)

    def discard(self, entity, record: dict) -> None:
        """Take back a record this instance just created: no audit, no webhook, no event."""
        schema = self._resolve(entity, None)[0]
        self._access.storages[schema.plural].delete(
            schema.plural, record[schema.lookup_field], soft=False, lookup_field=schema.lookup_field,
        )

    def update(self, entity, id, data: dict, *, user=None, set: dict | None = None) -> dict:
        schema, old, data = self._prepare_update(entity, id, data, user, set)
        self._audit_ready(schema)
        storage = self._access.storages[schema.plural]
        with self._storing(schema):
            item = storage.update(schema.plural, id, data, lookup_field=schema.lookup_field) if data else old
        if item is None:
            raise _not_found(schema)
        self._done("UPDATE", schema, item, user, old=old)
        return Record(item, schema)

    def check_update(self, entity, id, data: dict, *, user=None, set: dict | None = None) -> dict:
        """Everything update() checks, without writing. Returns the values that would be written."""
        return self._prepare_update(entity, id, data, user, set, dry_run=True)[2]

    def delete(self, entity, id, *, user=None) -> None:
        schema, role = self._resolve(entity, user)
        existing = self._access.readable(user, role, schema, id, schema.lookup_field)
        if existing is None:
            raise _not_found(schema)
        self._hooks.before(Change("delete", schema.name, user, record=dict(existing)))
        self._audit_ready(schema)
        storage = self._access.storages[schema.plural]
        with self._storing(schema):
            deleted = storage.delete(schema.plural, id, soft=schema.soft_delete, lookup_field=schema.lookup_field)
        if not deleted:
            raise _not_found(schema)
        self._done("DELETE", schema, existing, user)

    def restore(self, entity, id, *, user=None) -> None:
        schema, role = self._resolve(entity, user)
        record = self._access.may_restore(user, role, schema, id, schema.lookup_field)
        storage = self._access.storages[schema.plural]
        if record is None or not storage.restore(schema.plural, id, lookup_field=schema.lookup_field):
            raise _not_found(schema)
        self._broadcast(schema, "RESTORE", record)

    # -- your own routes ---------------------------------------------------

    def check_route(self, entity, operation: str, id: str, path_variables: list[str]) -> None:
        """At startup: a route that changes an owner's record must say which one."""
        schema = self._resolve(entity, None)[0]
        if schema.scope in ("owner", "both") and operation in ("update", "delete") and id and id not in path_variables:
            msg = (
                f'Route for {schema.name} "{operation}": the owner of the record cannot be checked, '
                f'there is no {{{id}}} in its path. Name it with id="...", or id="" and check the owner yourself.'
            )
            raise FlashAPIConfigError(msg)

    def guard(self, request, entity, operation: str, record_id, *, expects_id: bool = True):
        """The rules of the model on a route of your own. Returns the caller, or raises FlashAPIError."""
        schema = self._resolve(entity, None)[0]
        user, role, status = self._access.authorize(request, schema, operation)
        if status:
            code, message = {
                401: ("AUTHENTICATION_REQUIRED", "Authentication required"), 403: ("ACCESS_DENIED", "Forbidden"),
            }[status]
            raise FlashAPIError(code, message)
        auth = self._access.auth
        if user is None and auth is not None:
            user = auth.authenticate(request)  # a public model still tells the method who is calling
        if operation in ("update", "delete") and expects_id:
            if record_id is None:
                raise FlashAPIConfigError(f"{schema.name}: the route has no record to check the owner of")
            if schema.lookup_field == "id":
                try:
                    record_id = int(record_id)
                except (TypeError, ValueError):
                    pass
            if self._access.readable(user, role, schema, record_id, schema.lookup_field) is None:
                raise _not_found(schema)
        return user

    def present(self, value):
        """What a route returns, with the records shown as the generated routes show them."""
        if isinstance(value, Record):
            return filter_response(value, value.schema)
        if isinstance(value, Page):
            items = [self.present(item) for item in value.items]
            return create_list_response(items, value.total, value.page, value.size)
        if isinstance(value, (list, tuple)) and any(isinstance(v, Record) for v in value):
            return [self.present(item) for item in value]
        return value

    def route(self, entity, operation: str, *, id: str = "id"):
        """Decorator for a Flask or Django view: the rules of `entity` for `operation`.

        The caller is `g.flash_user` (Flask) or `request.flash_user` (Django).
        """
        def decorator(view):
            @wraps(view)
            def guarded(*args, **kwargs):
                django = bool(args) and hasattr(args[0], "META")
                if django:
                    request = args[0]
                else:
                    from flask import g, request
                try:
                    user = self.guard(request, entity, operation, kwargs.get(id) if id else None, expects_id=bool(id))
                    if django:
                        request.flash_user = user
                    else:
                        g.flash_user = user
                    result = view(*args, **kwargs)
                except FlashAPIError as refused:
                    if not django:
                        raise
                    from flashapi.adapters.django import _problem

                    return _problem(request, refused.message, refused.status, refused.code, **refused.extra)
                if isinstance(result, tuple) and result:
                    return (self.present(result[0]), *result[1:])
                result = self.present(result)
                if django and isinstance(result, (dict, list)):
                    from django.http import JsonResponse

                    return JsonResponse(result, safe=False)
                return result

            return guarded

        return decorator

    # -- internals ---------------------------------------------------------

    def _resolve(self, entity, user):
        schema = self._schemas.get(entity)
        if schema is None:
            raise LookupError(f"{entity!r} is not a model of this FlashAPI")
        auth = self._access.auth
        return schema, (auth.get_role(user) if auth is not None and user is not None else "admin")

    def _current_user(self, schema, user) -> dict:
        name, auth = schema.current_user_field, self._access.auth
        owner = auth.get_owner_id(user) if name and auth is not None and user is not None else None
        if owner is None:
            return {}
        return {name if any(f.name == name for f in schema.fields) else f"{name}_id": owner}

    @contextmanager
    def _storing(self, schema):
        """A refusal of the database is the fault of the data, not of the server."""
        try:
            yield
        except Exception as e:
            refused = conflict(e, {f.name for f in schema.fields if not f.hidden})
            if refused is None:
                raise
            raise refused from e

    def _prepare(self, entity, data: dict, user, set: dict | None, *, dry_run: bool = False):
        schema, role = self._resolve(entity, user)
        scope = self._access.scope(user, role, schema)
        if scope is None:
            raise FlashAPIError("ACCESS_DENIED", "Forbidden")
        data = {**filter_input(data, schema), **scope, **self._current_user(schema, user), **(set or {})}
        data = self._hooks.before(Change("create", schema.name, user, data, dry_run=dry_run))
        self._check(user, role, schema, data, creating=True)
        return schema, data

    def _prepare_update(self, entity, id, data: dict, user, set: dict | None, *, dry_run: bool = False):
        schema, role = self._resolve(entity, user)
        old = self._access.readable(user, role, schema, id, schema.lookup_field)
        if old is None:
            raise _not_found(schema)
        data = {**self._access.writable_on_update(user, role, schema, filter_input(data, schema)), **(set or {})}
        data = self._hooks.before(Change("update", schema.name, user, data, record=dict(old), dry_run=dry_run))
        self._check(user, role, schema, data)
        return schema, old, data

    def _check(self, user, role, schema, data: dict, *, creating: bool = False) -> None:
        required = {f.name for f in schema.fields if f.required}
        refused = missing_fields(schema, data) if creating else [
            {"field": name, "message": "Field required"} for name, value in data.items() if value is None and name in required
        ]
        limits = {f.name: f for f in schema.fields}
        for name, value in data.items():
            problem = broken(limits[name], value) if name in limits else None
            if problem:
                refused.append({"field": name, "message": problem})
        if refused:
            raise FlashAPIError("VALIDATION_FAILED", "Validation failed", details=refused)
        if not self._access.references_allowed(user, role, schema, data):
            raise FlashAPIError("UNKNOWN_REFERENCE", "Unknown reference")

    def _audit_ready(self, schema) -> None:
        """A write that could not be audited must fail before it changes anything."""
        if self._audit and schema.audit:
            self._audit.ready()

    def _done(self, action: str, schema, record: dict, user, old: dict | None = None) -> None:
        auth = self._access.auth
        record_write(
            schema, action, record, old=old,
            by=auth.get_user_identifier(user) if auth is not None and user is not None else "",
            audit=self._audit, webhook=self._webhook, metrics=self._metrics,
        )
        self._broadcast(schema, action, record)
        self._hooks.after(Change(action.lower(), schema.name, user, record=dict(record), old=dict(old) if old else None))

    def _broadcast_now(self, schema, action: str, record: dict) -> None:
        from flashapi.features.websocket import EVENT_MAP, broadcast_event

        event_type = EVENT_MAP.get(action)
        if event_type:
            broadcast_event(schema.name, event_type, **self._access.event(schema, action, record))
