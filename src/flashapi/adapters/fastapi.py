import logging
import uuid
from collections.abc import Callable
from datetime import date, datetime, time
from typing import Any

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, create_model

from flashapi.core import importing
from flashapi.core.access import MAX_BULK_ITEMS, Access, queryable_fields, same_origin
from flashapi.core.effects import record_write
from flashapi.core.operations import FlashAPIError, FlashOperations
from flashapi.core.problem import MEDIA_TYPE, problem
from flashapi.core.relations import find_expandable_fields, resolve_relations
from flashapi.core.response import create_item_response, create_list_response
from flashapi.core.schema import FieldType, Model, ModelSchema
from flashapi.core.visibility import export_fields, filter_response, select_fields, writable_fields
from flashapi.features import apply_filters, apply_search, apply_sorting, paginate
from flashapi.features.dashboard import DASHBOARD_HTML, MetricsCollector
from flashapi.features.export import CONTENT_TYPES, EXPORTERS
from flashapi.features.health import get_health_check
from flashapi.features.idempotency import Idempotency, IdempotencyStore
from flashapi.inspectors import inspect_model
from flashapi.storage.auto import AutoStorage
from flashapi.storage.cached import CachedStorage
from flashapi.storage.sqlalchemy import SQLAlchemyStorage

DEFAULT_BASE_PATH = "/api"


def _parse_lookup_id(value: str, lookup_field: str):
    """Parse the URL path parameter to the appropriate type."""
    if lookup_field == "id":
        try:
            return int(value)
        except ValueError:
            return value
    return value

FIELD_TYPE_TO_PYTHON = {
    FieldType.STRING: str,
    FieldType.TEXT: str,
    FieldType.INTEGER: int,
    FieldType.FLOAT: float,
    FieldType.BOOLEAN: bool,
    FieldType.DATE: date,
    FieldType.DATETIME: datetime,
    FieldType.TIME: time,
    FieldType.UUID: uuid.UUID,
    FieldType.JSON: dict,
    FieldType.BINARY: bytes,
}


def _build_pydantic_model(schema: ModelSchema, *, all_optional: bool = False) -> type[BaseModel]:
    fields = {}
    for f in schema.fields:
        if f.primary_key and f.auto_generated:
            continue
        if f.auto_generated or f.auto:
            continue
        if f.hidden or f.readonly:
            continue
        python_type = FIELD_TYPE_TO_PYTHON.get(f.type, str)
        if f.required and not all_optional:
            fields[f.name] = (python_type, ...)
        else:
            fields[f.name] = (python_type | None, None)
    suffix = "Update" if all_optional else "Create"
    return create_model(f"{schema.name}{suffix}", **fields)


def _problem(request: Request, message: str, status: int, code: str | None = None, **extra) -> JSONResponse:
    body = problem(message, status, code, instance=request.url.path, headers=request.headers, **extra)
    return JSONResponse(status_code=status, content=body, media_type=MEDIA_TYPE)


def _refused(request: Request, status: int) -> JSONResponse:
    message, code = {
        401: ("Authentication required", "AUTHENTICATION_REQUIRED"),
        403: ("Forbidden", "ACCESS_DENIED"),
        404: ("Not found", "NOT_FOUND"),
    }[status]
    return _problem(request, message, status, code)


def _bad_reference(request: Request) -> JSONResponse:
    return _problem(request, "Unknown reference", 400, "UNKNOWN_REFERENCE")


def _too_many(request: Request) -> JSONResponse:
    return _problem(request, f"At most {MAX_BULK_ITEMS} items per request", 413, "TOO_MANY_ITEMS")


class FlashAPI:
    """FastAPI adapter — generates a full CRUD API from models."""

    def __init__(
        self,
        models: list,
        *,
        engine=None,
        base_path: str = DEFAULT_BASE_PATH,
        database: str = "flashapi.db",
        docs: bool = True,
        formatter: Callable | None = None,
        audit: bool = True,
        webhook_urls: list[str] | None = None,
        rate_limit: int | None = None,
        rate_window: int = 60,
        auth_backend=None,
        trusted_origins: list[str] | None = None,
        idempotency: bool | IdempotencyStore = False,
    ) -> None:
        self._app = FastAPI(
            title="FlashAPI",
            description="Define your models. FlashAPI does the rest.",
            docs_url="/docs" if docs else None,
            redoc_url="/redoc" if docs else None,
        )
        self._base_path = base_path.rstrip("/")
        self._engine = engine
        self._session_factory = None
        if engine is not None:
            from sqlalchemy.orm import sessionmaker
            self._session_factory = sessionmaker(bind=engine)
        self._auto_storage = AutoStorage(database) if engine is None else None
        self._formatter = formatter
        self._schemas: list[ModelSchema] = []
        self._storages: dict[str, Any] = {}

        # Audit
        self._audit = None
        if audit and self._auto_storage:
            from flashapi.features.audit import AuditLog
            self._audit = AuditLog(self._auto_storage._conn)

        # Webhooks
        self._webhook = None
        if webhook_urls:
            from flashapi.features.webhooks import WebhookDispatcher
            self._webhook = WebhookDispatcher(webhook_urls)

        # Idempotency, added first so that the rate limiter wraps it
        guard = Idempotency.from_option(idempotency, auth_backend)
        if guard:
            self._add_idempotency_middleware(guard)

        # Rate limiting
        self._rate_limiter = None
        if rate_limit:
            from flashapi.features.rate_limit import RateLimiter
            self._rate_limiter = RateLimiter(limit=rate_limit, window=rate_window)
            self._add_rate_limit_middleware()

        # Metrics
        self._metrics = MetricsCollector()

        # Auth
        self._auth_backend = auth_backend
        self._access = Access(auth_backend, trusted_origins)
        self._trusted_origins = trusted_origins
        self._operations = FlashOperations(
            self._access, audit=self._audit, webhook=self._webhook, metrics=self._metrics,
            broadcast=self._schedule_broadcast,
        )
        self._loop = None  # the event loop of the server, known once a WebSocket connects
        self._tasks: set = set()

        for model_entry in models:
            self._prepare_model(model_entry)

        resolve_relations(self._schemas)

        for schema in self._schemas:
            self._metrics.register_entity(
                schema.name,
                soft_delete=schema.soft_delete,
                audit=schema.audit,
                webhook=bool(webhook_urls),
                rate_limited=bool(rate_limit),
                multi_tenant=schema.scope in ("tenant", "both"),
            )
            self._create_routes(schema)

        self._register_relations()
        self._add_error_handlers()
        self._add_dashboard_routes()
        self._add_websocket_route()
        self._add_api_root()
        self._add_health_routes()

    def _prepare_model(self, model_entry) -> None:
        wrapper = model_entry if isinstance(model_entry, Model) else Model(model_entry)

        schema = inspect_model(wrapper.model_class, plural=wrapper.plural)
        schema.permissions = wrapper.permissions
        schema.soft_delete = wrapper.soft_delete
        schema.audit = wrapper.audit
        schema.lookup_field = wrapper.lookup_field
        schema.access = wrapper.access
        schema.scope = wrapper.scope
        schema.tenant_field = wrapper.tenant_field
        schema.owner_field = wrapper.owner_field

        from flashapi.core.schema import validate_soft_delete
        validate_soft_delete(wrapper.model_class, wrapper.soft_delete)

        is_sa = hasattr(wrapper.model_class, "__table__") and hasattr(wrapper.model_class, "__tablename__")

        if is_sa and self._session_factory is not None:
            storage = SQLAlchemyStorage(self._session_factory, wrapper.model_class)
        else:
            self._auto_storage.ensure_table(schema, soft_delete=schema.soft_delete)
            storage = self._auto_storage

        schema.cache_ttl = wrapper.cache_ttl
        schema.importable, schema.import_max_rows = wrapper.importable, wrapper.import_max_rows
        storage = CachedStorage(storage, schema.cache_ttl)
        self._access.register(schema, storage)
        self._operations.register(schema, wrapper.model_class)
        self._storages[schema.plural] = storage
        self._schemas.append(schema)

    @property
    def operations(self) -> FlashOperations:
        """Read and write the models from your own code, with what the generated routes do."""
        return self._operations

    def _schedule_broadcast(self, schema: ModelSchema, action: str, record: dict) -> None:
        """Operations are synchronous, the connections are not: hand the event to the server's loop."""
        import asyncio

        from flashapi.features.websocket import EVENT_MAP, broadcast_event_async

        event_type = EVENT_MAP.get(action)
        if not event_type:
            return
        event = broadcast_event_async(schema.name, event_type, **self._access.event(schema, action, record))
        try:
            task = asyncio.get_running_loop().create_task(event)
            self._tasks.add(task)  # a task nobody holds can be collected before it runs
            task.add_done_callback(self._tasks.discard)
        except RuntimeError:
            if self._loop is None:  # no WebSocket has ever connected: nobody is listening
                asyncio.run(event)
            else:
                asyncio.run_coroutine_threadsafe(event, self._loop)

    def _add_error_handlers(self) -> None:
        """Validation, unknown routes and crashes of the API are problems too. Other routes keep FastAPI's."""
        from fastapi.exception_handlers import (
            http_exception_handler,
            request_validation_exception_handler,
        )
        from fastapi.exceptions import RequestValidationError
        from starlette.exceptions import HTTPException

        prefix = self._base_path + "/"

        def mine(request: Request) -> bool:
            # the API itself, and the routes of your own that carry the rules of a model
            return request.url.path.startswith(prefix) or getattr(request.scope.get("endpoint"), "_flash_route", False)

        @self._app.exception_handler(RequestValidationError)
        async def invalid(request: Request, exc: RequestValidationError):
            if not mine(request):
                return await request_validation_exception_handler(request, exc)
            details = [
                {"field": ".".join(str(part) for part in e["loc"][1:]) or str(e["loc"][0]), "message": e["msg"]}
                for e in exc.errors()
            ]
            return _problem(request, "Validation failed", 400, "VALIDATION_FAILED", details=details)

        @self._app.exception_handler(HTTPException)
        async def refused(request: Request, exc: HTTPException):
            if not mine(request):
                return await http_exception_handler(request, exc)
            code = {405: "OPERATION_NOT_ALLOWED"}.get(exc.status_code)
            return _problem(request, str(exc.detail), exc.status_code, code)

        @self._app.exception_handler(FlashAPIError)
        async def refused_by_operations(request: Request, exc: FlashAPIError):
            return _problem(request, exc.message, exc.status, exc.code, **exc.extra)

        @self._app.exception_handler(Exception)
        async def crashed(request: Request, exc: Exception):
            if not mine(request):
                raise exc
            # the cause stays in the server log, never in the answer
            logging.getLogger("flashapi").exception("Unhandled error on %s", request.url.path, exc_info=exc)
            return _problem(request, "Internal server error", 500, "INTERNAL_ERROR")

    def _add_dashboard_routes(self) -> None:
        bp = self._base_path
        metrics = self._metrics
        webhook = self._webhook
        access = self._access

        @self._app.get(f"{bp}/dashboard", tags=["Dashboard"], name="dashboard_html", include_in_schema=False)
        async def dashboard_html():
            from fastapi.responses import HTMLResponse
            return HTMLResponse(content=DASHBOARD_HTML)

        @self._app.get(f"{bp}/dashboard/metrics.json", tags=["Dashboard"], name="dashboard_metrics")
        async def dashboard_metrics(request: Request):
            status = access.dashboard_status(request)
            if status:
                return _refused(request, status)
            return metrics.get_metrics(webhook)

    def _add_websocket_route(self) -> None:
        import asyncio
        import json

        from starlette.websockets import WebSocket, WebSocketDisconnect

        from flashapi.features.websocket import get_hub

        bp = self._base_path
        auth_backend = self._auth_backend
        origins = self._trusted_origins

        class _FastAPIConnection:
            def __init__(self, ws: WebSocket) -> None:
                self._ws = ws

            async def send_message(self, message: str) -> None:
                await self._ws.send_text(message)

            def __hash__(self):
                return id(self._ws)

            def __eq__(self, other):
                return isinstance(other, _FastAPIConnection) and self._ws is other._ws

        @self._app.websocket(f"{bp}/ws")
        async def websocket_endpoint(websocket: WebSocket) -> None:
            headers = websocket.headers
            if not same_origin(headers.get("origin"), headers.get("host"), origins):
                await websocket.close(code=1008)
                return
            await websocket.accept()
            self._loop = asyncio.get_running_loop()
            hub = get_hub()
            conn = _FastAPIConnection(websocket)
            try:
                conn.user = auth_backend.authenticate(websocket) if auth_backend else None
            except Exception:
                conn.user = None  # this backend cannot read a WebSocket: protected events stay private
            try:
                while True:
                    text = await websocket.receive_text()
                    try:
                        msg = json.loads(text)
                    except (json.JSONDecodeError, ValueError):
                        continue

                    action = msg.get("action")
                    topic = msg.get("topic", "")

                    if action == "subscribe" and topic:
                        hub.subscribe(topic, conn)
                    elif action == "unsubscribe" and topic:
                        hub.unsubscribe(topic, conn)
            except WebSocketDisconnect:
                hub.remove_connection(conn)

    def _add_api_root(self) -> None:
        bp = self._base_path
        schemas = self._schemas

        @self._app.get(f"{bp}", tags=["Root"], name="api_root", include_in_schema=False)
        @self._app.get(f"{bp}/", tags=["Root"], name="api_root_slash", include_in_schema=False)
        async def api_root(request: Request):
            base = str(request.base_url).rstrip("/") + bp
            if not base.endswith("/"):
                base += "/"
            resources = {s.plural: base + s.plural + "/" for s in schemas}
            links = {
                "docs": base + "docs/",
                "openapi": base + "openapi.json",
                "dashboard": base + "dashboard/",
            }
            return {"resources": resources, "links": links}

    def _add_health_routes(self) -> None:
        """Add health check endpoints for production monitoring."""
        health_check = get_health_check()

        @self._app.get("/health", tags=["Health"], include_in_schema=False)
        async def liveness():
            """Liveness probe — is the application running?"""
            return health_check.liveness()

        @self._app.get("/ready", tags=["Health"], include_in_schema=False)
        async def readiness():
            """Readiness probe — is the application ready to serve traffic?"""
            data, status_code = health_check.readiness()
            return JSONResponse(content=data, status_code=status_code)

        # Register database check if using SQLAlchemy
        if self._session_factory:
            from sqlalchemy import text

            def check_database():
                try:
                    session = self._session_factory()
                    session.execute(text("SELECT 1"))
                    session.close()
                    return True
                except Exception:
                    return False
            health_check.register_check("database", check_database)

        # Mark ready after all routes are registered
        health_check.mark_ready()

    def _add_idempotency_middleware(self, guard: Idempotency) -> None:
        from starlette.middleware.base import BaseHTTPMiddleware

        base_path = self._base_path

        class IdempotencyMiddleware(BaseHTTPMiddleware):
            async def dispatch(self, request, call_next):
                path = request.url.path
                if not path.startswith(base_path + "/") or not guard.applies(request.method, request.headers):
                    return await call_next(request)
                if request.url.query:
                    path = f"{path}?{request.url.query}"
                answer, ticket = guard.begin(request, request.method, path, await request.body())
                if answer:
                    status, body, headers = answer
                    return Response(content=body, status_code=status, headers=headers)
                status, content, response = 500, b"", None
                try:
                    response = await call_next(request)
                    content = b"".join([chunk async for chunk in response.body_iterator])
                    status = response.status_code
                finally:
                    # shortcut: answers are stored as UTF-8 text, a binary one would not replay intact
                    content_type = response.headers.get("content-type") if response else None
                    guard.finish(ticket, status, content.decode("utf-8", "replace"), content_type)
                return Response(content=content, status_code=status, headers=dict(response.headers))

        self._app.add_middleware(IdempotencyMiddleware)

    def _add_rate_limit_middleware(self) -> None:
        from starlette.middleware.base import BaseHTTPMiddleware

        limiter = self._rate_limiter

        class RateLimitMiddleware(BaseHTTPMiddleware):
            async def dispatch(self, request, call_next):
                client_ip = request.client.host if request.client else "unknown"
                allowed, remaining, reset = limiter.check(client_ip)
                if not allowed:
                    return JSONResponse(
                        status_code=429,
                        media_type=MEDIA_TYPE,
                        content=problem("Rate limit exceeded", 429, "RATE_LIMITED", instance=request.url.path, headers=request.headers, retryAfter=reset),
                        headers={
                            "X-RateLimit-Limit": str(limiter.limit),
                            "X-RateLimit-Remaining": "0",
                            "X-RateLimit-Reset": str(reset),
                        },
                    )
                response = await call_next(request)
                response.headers["X-RateLimit-Limit"] = str(limiter.limit)
                response.headers["X-RateLimit-Remaining"] = str(remaining)
                response.headers["X-RateLimit-Reset"] = str(reset)
                return response

        self._app.add_middleware(RateLimitMiddleware)

    def _register_relations(self) -> None:
        parent_to_children = resolve_relations(self._schemas)
        formatter = self._formatter

        for parent_plural, relations in parent_to_children.items():
            for relation in relations:
                self._add_nested_list_route(
                    parent_plural=parent_plural,
                    child_plural=relation.target_plural,
                    foreign_key=relation.foreign_key,
                    child_storage=self._storages.get(relation.target_plural),
                    formatter=formatter,
                )

    def _check_auth(self, request: Request, operation: str, schema: ModelSchema):
        """Returns (user, role, error_response). error_response is None if access granted."""
        user, role, status = self._access.authorize(request, schema, operation)
        return user, role, _refused(request, status) if status else None

    def _get_scope_filter(self, user, role: str, schema: ModelSchema):
        """The values a record must have for this user ({} for no restriction)."""
        return self._access.scope(user, role, schema)

    def _get_performer(self, user) -> str:
        if self._auth_backend is None or user is None:
            return ""
        return self._auth_backend.get_user_identifier(user)

    def _record(self, schema: ModelSchema, action: str, record: dict, user, old: dict | None = None) -> None:
        record_write(
            schema, action, record, old=old, by=self._get_performer(user),
            audit=self._audit, webhook=self._webhook, metrics=self._metrics,
        )

    async def _broadcast(self, schema: ModelSchema, action: str, record: dict) -> None:
        from flashapi.features.websocket import EVENT_MAP, broadcast_event_async
        event_type = EVENT_MAP.get(action)
        if event_type:
            await broadcast_event_async(schema.name, event_type, **self._access.event(schema, action, record))

    def _create_routes(self, schema: ModelSchema) -> None:
        table = schema.plural
        field_names = queryable_fields(schema)
        input_fields = writable_fields(schema)
        formatter = self._formatter
        storage = self._storages[table]
        expandable = find_expandable_fields(schema)
        create_model_cls = _build_pydantic_model(schema)
        update_model_cls = _build_pydantic_model(schema, all_optional=True)
        model_schema = schema
        lookup_field = schema.lookup_field

        if "list" in schema.permissions:
            self._add_list_route(table, field_names, formatter, storage, schema.name, expandable, model_schema)
            self._add_export_route(table, storage, schema.name, model_schema)

        if "create" in schema.permissions:
            self._add_create_route(table, input_fields, formatter, storage, schema.name, create_model_cls, model_schema)
            self._add_bulk_create_route(table, input_fields, formatter, storage, schema.name, model_schema)
            if schema.importable:
                self._add_import_routes(table, schema.name, model_schema)

        if "delete" in schema.permissions and schema.soft_delete:
            self._add_restore_route(table, storage, schema.name, lookup_field, model_schema=schema)

        if "read" in schema.permissions:
            self._add_read_route(table, formatter, storage, schema.name, expandable, model_schema, lookup_field)
            if schema.audit:
                self._add_history_route(table, schema.name, lookup_field, model_schema=schema)

        if "update" in schema.permissions:
            # bulk first: /{item_id} would otherwise capture "bulk"
            self._add_bulk_update_route(table, input_fields, formatter, storage, schema.name, model_schema, lookup_field)
            self._add_update_route(table, input_fields, formatter, storage, schema.name, update_model_cls, model_schema, lookup_field)

        if "delete" in schema.permissions:
            self._add_bulk_delete_route(table, storage, schema.name, model_schema, lookup_field)
            self._add_delete_route(table, storage, schema.name, lookup_field)

    def _add_list_route(self, table, field_names, formatter, storage, tag, expandable, model_schema) -> None:
        bp = self._base_path
        metrics = self._metrics
        supports_soft_delete = model_schema.soft_delete

        @self._app.get(f"{bp}/{table}", tags=[tag], name=f"{table}_list")
        async def route(
            request: Request,
            page: int = Query(0, ge=0),
            size: int = Query(20, ge=1, le=100),
            sort: str | None = None,
            search: str | None = None,
            expand: str | None = None,
            deleted: bool = False,
        ):
            user, role, err = self._check_auth(request, "list", model_schema)
            if err:
                return err

            only_deleted = deleted and supports_soft_delete
            items = storage.cached_list_all(table, only_deleted=only_deleted)

            scope_filter = self._get_scope_filter(user, role, model_schema)
            if scope_filter:
                items = [i for i in items if all(i.get(k) == v for k, v in scope_filter.items())]

            params = dict(request.query_params)
            items = apply_filters(items, params, field_names)
            if search:
                metrics.record("SEARCH", tag)
            items = apply_search(items, search, field_names)
            items = apply_sorting(items, sort, field_names)
            page_items, total = paginate(items, page, size)

            if expand:
                page_items = self._expand_items(request, page_items, expand, expandable)

            metrics.record("READ", tag)
            page_items = [filter_response(item, model_schema) for item in page_items]

            # Apply field selection if ?fields parameter provided
            fields_param = request.query_params.get("fields")
            if fields_param:
                field_list = [f.strip() for f in fields_param.split(",")]
                page_items = [select_fields(item, field_list, model_schema) for item in page_items]

            return create_list_response(page_items, total, page, size, formatter)

    def _add_read_route(self, table, formatter, storage, tag, expandable, model_schema, lookup_field="id") -> None:
        bp = self._base_path
        lf = lookup_field

        @self._app.get(f"{bp}/{table}/{{item_id}}", tags=[tag], name=f"{table}_read")
        async def route(request: Request, item_id: str, expand: str | None = None):
            user, role, err = self._check_auth(request, "read", model_schema)
            if err:
                return err

            lookup_id = _parse_lookup_id(item_id, lf)
            item = storage.cached_get(table, lookup_id, lookup_field=lf)
            if item is None:
                return _problem(request, "Not found", 404, "NOT_FOUND")

            scope_filter = self._get_scope_filter(user, role, model_schema)
            if scope_filter and not all(item.get(k) == v for k, v in scope_filter.items()):
                return _problem(request, "Not found", 404, "NOT_FOUND")

            if expand:
                item = self._expand_items(request, [item], expand, expandable)[0]

            item = filter_response(item, model_schema)

            # Apply field selection if ?fields parameter provided
            fields_param = request.query_params.get("fields")
            if fields_param:
                field_list = [f.strip() for f in fields_param.split(",")]
                item = select_fields(item, field_list, model_schema)

            return create_item_response(item, formatter)

    def _add_history_route(self, table, entity_name, lookup_field="id", model_schema=None) -> None:
        bp = self._base_path
        audit = self._audit
        _schema = model_schema
        access = self._access

        @self._app.get(f"{bp}/{table}/{{item_id}}/history", tags=[entity_name], name=f"{table}_history")
        async def route(request: Request, item_id: str):
            user, role, err = self._check_auth(request, "read", _schema)
            if err:
                return err

            if audit is None:
                return _problem(request, "Audit not enabled", 404, "FEATURE_DISABLED")
            history = access.history(user, role, _schema, item_id, audit)
            if history is None:
                return _refused(request, 404)
            return {"data": history}

    def _add_create_route(self, table, input_fields, formatter, storage, tag, body_model, model_schema) -> None:
        bp = self._base_path

        @self._app.post(f"{bp}/{table}", status_code=201, tags=[tag], name=f"{table}_create")
        async def route(request: Request, body: body_model):
            user, role, err = self._check_auth(request, "create", model_schema)
            if err:
                return err

            data = {k: v for k, v in body.model_dump(exclude_unset=True).items() if k in input_fields}

            scope_filter = self._get_scope_filter(user, role, model_schema)
            if scope_filter:
                data.update(scope_filter)
            if not self._access.references_allowed(user, role, model_schema, data):
                return _bad_reference(request)

            item = storage.create(table, data)
            self._record(model_schema, "CREATE", item, user)
            await self._broadcast(model_schema, "CREATE", item)
            item = filter_response(item, model_schema)
            return create_item_response(item, formatter)

    def _add_update_route(self, table, input_fields, formatter, storage, tag, body_model, model_schema, lookup_field="id") -> None:
        bp = self._base_path
        lf = lookup_field

        @self._app.put(f"{bp}/{table}/{{item_id}}", tags=[tag], name=f"{table}_update")
        async def route(request: Request, item_id: str, body: body_model):
            user, role, err = self._check_auth(request, "update", model_schema)
            if err:
                return err

            lookup_id = _parse_lookup_id(item_id, lf)
            old_item = storage.get(table, lookup_id, lookup_field=lf)
            if old_item is None:
                return _problem(request, "Not found", 404, "NOT_FOUND")

            scope_filter = self._get_scope_filter(user, role, model_schema)
            if scope_filter and not all(old_item.get(k) == v for k, v in scope_filter.items()):
                return _problem(request, "Not found", 404, "NOT_FOUND")

            data = {k: v for k, v in body.model_dump(exclude_unset=True).items() if k in input_fields}
            data = self._access.writable_on_update(user, role, model_schema, data)
            if not self._access.references_allowed(user, role, model_schema, data):
                return _bad_reference(request)
            item = storage.update(table, lookup_id, data, lookup_field=lf) if data else old_item
            if item is None:
                return _problem(request, "Not found", 404, "NOT_FOUND")
            self._record(model_schema, "UPDATE", item, user, old=old_item)
            await self._broadcast(model_schema, "UPDATE", item)
            item = filter_response(item, model_schema)
            return create_item_response(item, formatter)

    def _add_delete_route(self, table, storage, tag, lookup_field="id") -> None:
        bp = self._base_path
        lf = lookup_field
        schema_soft_delete = next((s.soft_delete for s in self._schemas if s.name == tag), False)
        _model_schema = next((s for s in self._schemas if s.name == tag), None)

        @self._app.delete(f"{bp}/{table}/{{item_id}}", status_code=204, tags=[tag], name=f"{table}_delete")
        async def route(request: Request, item_id: str):
            if _model_schema:
                user, role, err = self._check_auth(request, "delete", _model_schema)
                if err:
                    return err
            else:
                user, role = None, "admin"

            lookup_id = _parse_lookup_id(item_id, lf)
            existing = storage.get(table, lookup_id, lookup_field=lf)
            if existing is None:
                return _problem(request, "Not found", 404, "NOT_FOUND")

            if _model_schema:
                scope_filter = self._get_scope_filter(user, role, _model_schema)
                if scope_filter and not all(existing.get(k) == v for k, v in scope_filter.items()):
                    return _problem(request, "Not found", 404, "NOT_FOUND")

            deleted = storage.delete(table, lookup_id, soft=schema_soft_delete, lookup_field=lf)
            if not deleted:
                return _problem(request, "Not found", 404, "NOT_FOUND")
            self._record(_model_schema, "DELETE", existing, user)
            await self._broadcast(_model_schema, "DELETE", existing)
            return None

    def _add_export_route(self, table, storage, tag, model_schema) -> None:
        bp = self._base_path

        @self._app.get(f"{bp}/{table}/export", tags=[tag], name=f"{table}_export")
        async def route(request: Request, format: str = Query("csv"), fields: str = Query("")):
            user, role, err = self._check_auth(request, "export", model_schema)
            if err:
                return err

            fmt = format.lower()
            if fmt not in EXPORTERS:
                return _problem(request, f"Unsupported format: {fmt}. Use csv, xlsx, or pdf", 400, "FORMAT_UNAVAILABLE")
            items = storage.list_all(table)

            scope_filter = self._get_scope_filter(user, role, model_schema)
            if scope_filter:
                items = [i for i in items if all(i.get(k) == v for k, v in scope_filter.items())]

            all_fields = sorted(export_fields(model_schema))
            if fields:
                export_cols = [f for f in fields.split(",") if f in all_fields]
                if not export_cols:
                    return _problem(request, f"No valid fields. Available: {', '.join(all_fields)}", 400, "INVALID_PARAMETER")
            else:
                export_cols = all_fields
            try:
                content = EXPORTERS[fmt](items, export_cols)
            except ImportError as e:
                return _problem(request, str(e), 400, "FORMAT_UNAVAILABLE")
            return Response(
                content=content,
                media_type=CONTENT_TYPES[fmt],
                headers={"Content-Disposition": f'attachment; filename="{table}.{fmt}"'},
            )

    def _add_import_routes(self, table, tag, model_schema) -> None:
        bp, operations = self._base_path, self._operations

        def refused(request, e: importing.ImportRefused):
            return _problem(request, e.message, e.status, e.code)

        @self._app.get(f"{bp}/{table}/import/template", tags=[tag], name=f"{table}_import_template")
        async def template(request: Request, format: str = Query("csv")):
            _, _, err = self._check_auth(request, "create", model_schema)
            if err:
                return err
            try:
                content, content_type = importing.template(model_schema, format.lower())
            except importing.ImportRefused as e:
                return refused(request, e)
            return Response(
                content, media_type=content_type,
                headers={"Content-Disposition": f'attachment; filename="{table}-template.{format.lower()}"'},
            )

        @self._app.post(f"{bp}/{table}/import", tags=[tag], name=f"{table}_import")
        async def run(request: Request):
            user, _, err = self._check_auth(request, "create", model_schema)
            if err:
                return err
            upload = (await request.form()).get("file")
            raw = None if upload is None or isinstance(upload, str) else await upload.read()
            try:
                status, body, content_type = importing.handle(
                    operations, model_schema, user, raw, getattr(upload, "filename", "") or "", request.query_params,
                )
            except importing.ImportRefused as e:
                return refused(request, e)
            return Response(body, status_code=status, media_type=content_type)

    def _add_bulk_create_route(self, table, input_fields, formatter, storage, tag, model_schema) -> None:
        bp = self._base_path

        @self._app.post(f"{bp}/{table}/bulk", status_code=201, tags=[tag], name=f"{table}_bulk_create")
        async def route(request: Request):
            user, role, err = self._check_auth(request, "create", model_schema)
            if err:
                return err

            body = await request.json()
            if not isinstance(body, list):
                return _problem(request, "Request body must be a JSON array", 400, "LIST_EXPECTED")
            if len(body) > MAX_BULK_ITEMS:
                return _too_many(request)

            scope_filter = self._get_scope_filter(user, role, model_schema)
            succeeded = 0
            failed = 0
            results = []
            written = []
            for item_data in body:
                try:
                    data = {k: v for k, v in item_data.items() if k in input_fields}
                    if scope_filter:
                        data.update(scope_filter)
                    if not self._access.references_allowed(user, role, model_schema, data):
                        failed += 1
                        continue
                    item = storage.create(table, data)
                    written.append((item, None))
                    item = filter_response(item, model_schema)
                    results.append(item)
                    succeeded += 1
                except Exception:
                    failed += 1
            for record, old in written:
                self._record(model_schema, "CREATE", record, user, old=old)
                await self._broadcast(model_schema, "CREATE", record)
            return {
                "data": results,
                "meta": {"total": len(body), "succeeded": succeeded, "failed": failed},
            }

    def _add_bulk_update_route(self, table, input_fields, formatter, storage, tag, model_schema, lookup_field) -> None:
        bp = self._base_path
        lf = lookup_field

        @self._app.put(f"{bp}/{table}/bulk", status_code=200, tags=[tag], name=f"{table}_bulk_update")
        async def route(request: Request):
            user, role, err = self._check_auth(request, "update", model_schema)
            if err:
                return err

            body = await request.json()
            if not isinstance(body, list):
                return _problem(request, "Request body must be a JSON array", 400, "LIST_EXPECTED")
            if len(body) > MAX_BULK_ITEMS:
                return _too_many(request)

            scope_filter = self._get_scope_filter(user, role, model_schema)
            succeeded = 0
            failed = 0
            results = []
            written = []
            for item_data in body:
                try:
                    item_id = item_data.get(lf)
                    if item_id is None:
                        failed += 1
                        continue
                    lookup_id = _parse_lookup_id(str(item_id), lf)
                    existing = storage.get(table, lookup_id, lookup_field=lf)
                    if existing is None:
                        failed += 1
                        continue
                    if scope_filter and not all(existing.get(k) == v for k, v in scope_filter.items()):
                        failed += 1
                        continue
                    data = {k: v for k, v in item_data.items() if k in input_fields and k != lf}
                    data = self._access.writable_on_update(user, role, model_schema, data)
                    if not self._access.references_allowed(user, role, model_schema, data):
                        failed += 1
                        continue
                    item = storage.update(table, lookup_id, data, lookup_field=lf) if data else existing
                    if item:
                        written.append((item, existing))
                        item = filter_response(item, model_schema)
                        results.append(item)
                        succeeded += 1
                    else:
                        failed += 1
                except Exception:
                    failed += 1
            for record, old in written:
                self._record(model_schema, "UPDATE", record, user, old=old)
                await self._broadcast(model_schema, "UPDATE", record)
            return {
                "data": results,
                "meta": {"total": len(body), "succeeded": succeeded, "failed": failed},
            }

    def _add_bulk_delete_route(self, table, storage, tag, model_schema, lookup_field) -> None:
        bp = self._base_path
        lf = lookup_field
        soft = model_schema.soft_delete if model_schema else False

        @self._app.delete(f"{bp}/{table}/bulk", status_code=200, tags=[tag], name=f"{table}_bulk_delete")
        async def route(request: Request):
            user, role, err = self._check_auth(request, "delete", model_schema)
            if err:
                return err

            body = await request.json()
            if not isinstance(body, list):
                return _problem(request, "Request body must be a JSON array", 400, "LIST_EXPECTED")
            if len(body) > MAX_BULK_ITEMS:
                return _too_many(request)

            scope_filter = self._get_scope_filter(user, role, model_schema)
            succeeded = 0
            failed = 0
            written = []
            for item_id in body:
                try:
                    lookup_id = _parse_lookup_id(str(item_id), lf)
                    existing = storage.get(table, lookup_id, lookup_field=lf)
                    if existing is None:
                        failed += 1
                        continue
                    if scope_filter and not all(existing.get(k) == v for k, v in scope_filter.items()):
                        failed += 1
                        continue
                    deleted = storage.delete(table, lookup_id, soft=soft, lookup_field=lf)
                    if deleted:
                        written.append((existing, None))
                        succeeded += 1
                    else:
                        failed += 1
                except Exception:
                    failed += 1
            for record, old in written:
                self._record(model_schema, "DELETE", record, user, old=old)
                await self._broadcast(model_schema, "DELETE", record)
            return {
                "data": [],
                "meta": {"total": len(body), "succeeded": succeeded, "failed": failed},
            }

    def _add_restore_route(self, table, storage, tag, lookup_field="id", model_schema=None) -> None:
        bp = self._base_path
        lf = lookup_field
        _schema = model_schema
        access = self._access

        @self._app.post(f"{bp}/{table}/{{item_id}}/restore", status_code=204, tags=[tag], name=f"{table}_restore")
        async def route(request: Request, item_id: str):
            user, role, err = self._check_auth(request, "delete", _schema)
            if err:
                return err

            lookup_id = _parse_lookup_id(item_id, lf)
            if access.may_restore(user, role, _schema, item_id, lf) is None:
                return _refused(request, 404)
            restored = storage.restore(table, lookup_id, lookup_field=lf)
            if not restored:
                return _problem(request, "Not found", 404, "NOT_FOUND")
            return None

    def _add_nested_list_route(self, parent_plural, child_plural, foreign_key, child_storage, formatter) -> None:
        bp = self._base_path
        parent = self._access.schemas[parent_plural]
        child = self._access.schemas[child_plural]

        @self._app.get(
            f"{bp}/{parent_plural}/{{parent_id}}/{child_plural}",
            tags=[parent_plural.title()],
            name=f"{parent_plural}_{child_plural}_nested",
        )
        async def route(
            request: Request,
            parent_id: int,
            page: int = Query(0, ge=0),
            size: int = Query(20, ge=1, le=100),
            sort: str | None = None,
            search: str | None = None,
        ):
            user, role, err = self._check_auth(request, "read", parent)
            if err:
                return err
            if self._access.readable(user, role, parent, parent_id) is None:
                return _problem(request, "Parent not found", 404, "NOT_FOUND")
            user, role, err = self._check_auth(request, "list", child)
            if err:
                return err

            scope = self._get_scope_filter(user, role, child)
            items = [
                i for i in child_storage.list_all(child_plural)
                if i.get(foreign_key) == parent_id and all(i.get(k) == v for k, v in scope.items())
            ]
            fields = queryable_fields(child)
            items = apply_sorting(apply_search(items, search, fields), sort, fields)

            page_items, total = paginate(items, page, size)
            page_items = [filter_response(item, child) for item in page_items]
            return create_list_response(page_items, total, page, size, formatter)

    def _expand_items(self, request, items, expand_param, expandable):
        expand_fields = [f.strip() for f in expand_param.split(",")]
        expanded_items = []

        for item in items:
            item_copy = dict(item)
            for field_name in expand_fields:
                fk_value = item_copy.get(f"{field_name}_id")
                if field_name in expandable and fk_value is not None:
                    related = self._access.related(request, expandable[field_name], fk_value)
                    if related:
                        item_copy[field_name] = related
            expanded_items.append(item_copy)

        return expanded_items

    def _custom(self, method: str, path: str, tag: str, summary: str, entity, operation, id: str, kwargs: dict):
        """A route of your own. With `entity`, the rules of that model apply to it: see _with_rules."""
        def decorator(func):
            handler = func
            if entity is not None:
                handler = self._with_rules(func, path, entity, operation, id, kwargs)
            getattr(self._app, method)(path, tags=[tag], summary=summary or f"{method.upper()} {path}", **kwargs)(handler)
            return func
        return decorator

    def _with_rules(self, func, path: str, entity, operation: str | None, id: str, kwargs: dict):
        """Before the route: the permission of `operation`, the tenant or owner scope, and for an update
        or a delete the record named by the path variable `id`. The caller is request.state.flash_user.
        After it: the records you return are shown without their hidden fields."""
        import re
        from functools import wraps
        from inspect import iscoroutinefunction

        from fastapi import Depends

        if not operation:
            raise ValueError("operation is required with entity")
        operations = self._operations
        operations.check_route(entity, operation, id, re.findall(r"{(\w+)(?::\w+)?}", path))

        async def rules(request: Request) -> None:
            record_id = request.path_params.get(id) if id else None
            request.state.flash_user = operations.guard(request, entity, operation, record_id, expects_id=bool(id))

        kwargs["dependencies"] = [*kwargs.get("dependencies", []), Depends(rules)]
        if iscoroutinefunction(func):
            @wraps(func)
            async def wrapper(*args, **kw):
                return operations.present(await func(*args, **kw))
        else:
            @wraps(func)
            def wrapper(*args, **kw):
                return operations.present(func(*args, **kw))
        wrapper._flash_route = True
        return wrapper

    def get(self, path: str, *, tag: str = "Custom", summary: str = "", entity=None, operation=None, id: str = "id", **kwargs):
        return self._custom("get", path, tag, summary, entity, operation, id, kwargs)

    def post(self, path: str, *, tag: str = "Custom", summary: str = "", entity=None, operation=None, id: str = "id", **kwargs):
        return self._custom("post", path, tag, summary, entity, operation, id, kwargs)

    def put(self, path: str, *, tag: str = "Custom", summary: str = "", entity=None, operation=None, id: str = "id", **kwargs):
        return self._custom("put", path, tag, summary, entity, operation, id, kwargs)

    def delete(self, path: str, *, tag: str = "Custom", summary: str = "", entity=None, operation=None, id: str = "id", **kwargs):
        return self._custom("delete", path, tag, summary, entity, operation, id, kwargs)

    def patch(self, path: str, *, tag: str = "Custom", summary: str = "", entity=None, operation=None, id: str = "id", **kwargs):
        return self._custom("patch", path, tag, summary, entity, operation, id, kwargs)

    @property
    def app(self):
        return self._app

    def run(self, host: str = "0.0.0.0", port: int = 8000, **kwargs) -> None:
        import uvicorn
        uvicorn.run(self._app, host=host, port=port, **kwargs)
