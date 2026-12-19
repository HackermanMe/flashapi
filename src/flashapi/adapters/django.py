from __future__ import annotations

from typing import TYPE_CHECKING

from flashapi.core import importing
from flashapi.core.access import MAX_BULK_ITEMS, Access, queryable_fields
from flashapi.core.custom_routes import (
    CustomRoute,
    custom_routes_to_openapi_paths,
    discover_django_views,
)
from flashapi.core.effects import record_write
from flashapi.core.operations import FlashAPIError, FlashOperations
from flashapi.core.problem import MEDIA_TYPE, problem
from flashapi.core.response import create_item_response, create_list_response
from flashapi.core.schema import Model, ModelSchema
from flashapi.core.visibility import (
    export_fields,
    filter_response,
    missing_fields,
    select_fields,
    writable_fields,
)
from flashapi.docs.openapi import generate_openapi_schema, get_swagger_html
from flashapi.features import apply_filters, apply_search, apply_sorting, paginate
from flashapi.features.health import get_health_check
from flashapi.features.idempotency import Idempotency, IdempotencyStore, guard_django_view
from flashapi.inspectors import inspect_model
from flashapi.storage.cached import CachedStorage
from flashapi.storage.orm import DjangoORMStorage

if TYPE_CHECKING:
    from collections.abc import Callable

DEFAULT_BASE_PATH = "/api"


def generate_urls(
    models: list[type | Model],
    *,
    custom_routes: list[CustomRoute] | None = None,
    extra_views: list | None = None,
    base_path: str = DEFAULT_BASE_PATH,
    docs: bool = True,
    formatter: Callable | None = None,
    webhook_urls: list[str] | None = None,
    rate_limit: int | None = None,
    rate_window: int = 60,
    auth_backend=None,
    trusted_origins: list[str] | None = None,
    idempotency: bool | IdempotencyStore = False,
):
    """Generate Django URL patterns for the given models (spec v1 compliant)."""
    urlpatterns = []
    all_schemas: list[ModelSchema] = []
    access = Access(auth_backend, trusted_origins)
    guard = Idempotency.from_option(idempotency, auth_backend)

    # Webhooks
    webhook = None
    if webhook_urls:
        from flashapi.features.webhooks import WebhookDispatcher
        webhook = WebhookDispatcher(webhook_urls)

    # Rate limiting
    rate_limiter = None
    if rate_limit:
        from flashapi.features.rate_limit import RateLimiter
        rate_limiter = RateLimiter(limit=rate_limit, window=rate_window)

    # Metrics
    from flashapi.features.dashboard import MetricsCollector
    metrics = MetricsCollector()

    # Audit (in-memory SQLite for Django adapter)
    audit_log = None
    try:
        import sqlite3
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        conn.row_factory = sqlite3.Row
        from flashapi.features.audit import AuditLog
        audit_log = AuditLog(conn)
    except Exception:
        pass

    operations = FlashOperations(access, audit=audit_log, webhook=webhook, metrics=metrics)
    global _OPERATIONS
    _OPERATIONS = operations

    for model_entry in models:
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
        schema.current_user_field = wrapper.current_user_field

        from flashapi.core.schema import validate_soft_delete
        validate_soft_delete(wrapper.model_class, wrapper.soft_delete)

        storage = DjangoORMStorage(wrapper.model_class)
        schema.cache_ttl = wrapper.cache_ttl
        schema.importable, schema.import_max_rows = wrapper.importable, wrapper.import_max_rows
        storage = CachedStorage(storage, schema.cache_ttl)
        access.register(schema, storage)
        operations.register(schema, wrapper.model_class)
        all_schemas.append(schema)

        metrics.register_entity(
            schema.name,
            soft_delete=schema.soft_delete,
            audit=schema.audit,
            webhook=bool(webhook_urls),
            rate_limited=bool(rate_limit),
            multi_tenant=schema.scope in ("tenant", "both"),
        )

        patterns = _create_django_views(
            schema, storage, formatter,
            audit_log=audit_log, webhook=webhook, metrics=metrics,
            auth_backend=auth_backend, access=access, operations=operations,
        )
        if guard:
            for pattern in patterns:
                pattern.callback = guard_django_view(pattern.callback, guard)
        urlpatterns.extend(patterns)

    # Dashboard
    urlpatterns.extend(_create_dashboard_views(metrics, webhook, access))

    # Rate limiting middleware class (user must add to MIDDLEWARE)
    if rate_limiter:
        _register_rate_limit_middleware(rate_limiter)

    if docs:
        urlpatterns.extend(_create_docs_views(
            all_schemas, custom_routes or [], extra_views or [],
        ))

    urlpatterns.extend(_create_api_root_view(all_schemas, docs))
    urlpatterns.extend(_create_health_views())

    return urlpatterns


def _create_api_root_view(schemas: list[ModelSchema], docs: bool):
    from django.http import JsonResponse
    from django.urls import path

    def api_root(request):
        resources = {}
        base = request.build_absolute_uri(request.path)
        if not base.endswith("/"):
            base += "/"
        for schema in schemas:
            resources[schema.plural] = base + schema.plural + "/"
        links = {}
        if docs:
            links["docs"] = base + "docs/"
            links["openapi"] = base + "openapi.json"
        links["dashboard"] = base + "dashboard/"
        return JsonResponse({"resources": resources, "links": links})

    return [path("", api_root, name="flashapi_root")]


_OPERATIONS = None


def get_operations() -> FlashOperations:
    """The operations of the last generate_urls() call: use the models from your own code."""
    if _OPERATIONS is None:
        raise RuntimeError("generate_urls() has not run yet")
    return _OPERATIONS


class FlashAPIErrorMiddleware:
    """Add 'flashapi.adapters.django.FlashAPIErrorMiddleware' to MIDDLEWARE so that a FlashAPIError
    raised by your own views becomes a problem document."""

    def __init__(self, get_response) -> None:
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_exception(self, request, exception):
        if isinstance(exception, FlashAPIError):
            return _problem(request, exception.message, exception.status, exception.code, **exception.extra)
        return None


def _register_rate_limit_middleware(rate_limiter) -> None:
    """Store rate_limiter globally for FlashAPIRateLimitMiddleware to pick up."""
    global _RATE_LIMITER
    _RATE_LIMITER = rate_limiter


_RATE_LIMITER = None


class FlashAPIRateLimitMiddleware:
    """Django middleware for rate limiting. Add 'flashapi.adapters.django.FlashAPIRateLimitMiddleware' to MIDDLEWARE."""

    def __init__(self, get_response) -> None:
        self.get_response = get_response

    def __call__(self, request):
        from django.http import JsonResponse

        if _RATE_LIMITER is None:
            return self.get_response(request)

        client_ip = self._get_client_ip(request)
        allowed, remaining, reset = _RATE_LIMITER.check(client_ip)

        if not allowed:
            response = JsonResponse(
                problem("Rate limit exceeded", 429, "RATE_LIMITED", instance=request.path, headers=request.headers, retryAfter=reset),
                status=429,
                content_type=MEDIA_TYPE,
            )
            response["X-RateLimit-Limit"] = str(_RATE_LIMITER.limit)
            response["X-RateLimit-Remaining"] = "0"
            response["X-RateLimit-Reset"] = str(reset)
            return response

        response = self.get_response(request)
        response["X-RateLimit-Limit"] = str(_RATE_LIMITER.limit)
        response["X-RateLimit-Remaining"] = str(remaining)
        response["X-RateLimit-Reset"] = str(reset)
        return response

    def _get_client_ip(self, request):
        # X-Forwarded-For is written by the client: behind a proxy, let it set REMOTE_ADDR
        return request.META.get("REMOTE_ADDR", "unknown")


def _problem(request, message: str, status: int, code: str | None = None, **extra):
    from django.http import JsonResponse

    body = problem(message, status, code, instance=request.path, headers=request.headers, **extra)
    return JsonResponse(body, status=status, content_type=MEDIA_TYPE)


def _refused(request, status: int):
    message, code = {
        401: ("Authentication required", "AUTHENTICATION_REQUIRED"),
        403: ("Forbidden", "ACCESS_DENIED"),
        404: ("Not found", "NOT_FOUND"),
    }[status]
    return _problem(request, message, status, code)


def _bad_reference(request):
    return _problem(request, "Unknown reference", 400, "UNKNOWN_REFERENCE")


def _too_many(request):
    return _problem(request, f"At most {MAX_BULK_ITEMS} items per request", 413, "TOO_MANY_ITEMS")


def _create_dashboard_views(metrics, webhook, access):
    from django.http import HttpResponse, JsonResponse
    from django.urls import path

    from flashapi.features.dashboard import DASHBOARD_HTML

    def dashboard_html(request):
        return HttpResponse(DASHBOARD_HTML, content_type="text/html")

    def dashboard_metrics(request):
        status = access.dashboard_status(request)
        if status:
            return _refused(request, status)
        return JsonResponse(metrics.get_metrics(webhook))

    return [
        path("dashboard/", dashboard_html, name="flashapi_dashboard"),
        path("dashboard/metrics.json", dashboard_metrics, name="flashapi_dashboard_metrics"),
    ]


def _create_docs_views(schemas: list[ModelSchema], custom_routes: list[CustomRoute], extra_views: list):
    from django.http import HttpResponse, JsonResponse
    from django.urls import path

    openapi_spec = generate_openapi_schema(schemas, trailing_slash=True)

    if custom_routes:
        custom_paths = custom_routes_to_openapi_paths(custom_routes, trailing_slash=True)
        openapi_spec["paths"].update(custom_paths)

    if extra_views:
        discovered = discover_django_views(extra_views, trailing_slash=True)
        openapi_spec["paths"].update(discovered)

    def openapi_json(request):
        spec = dict(openapi_spec)
        base_path = request.path.rsplit("openapi.json", 1)[0]
        spec["servers"] = [{"url": base_path}]
        return JsonResponse(spec, safe=False)

    def docs_ui(request):
        base_path = request.path.rsplit("docs/", 1)[0]
        openapi_url = f"{base_path}openapi.json"
        html = get_swagger_html(title="FlashAPI", openapi_url=openapi_url)
        return HttpResponse(html, content_type="text/html")

    return [
        path("openapi.json", openapi_json, name="flashapi_openapi"),
        path("docs/", docs_ui, name="flashapi_docs"),
    ]


def _create_django_views(
    schema: ModelSchema,
    storage: DjangoORMStorage,
    formatter: Callable | None,
    *,
    audit_log=None,
    webhook=None,
    metrics=None,
    auth_backend=None,
    access=None,
    operations=None,
):
    import json

    from django.http import HttpResponse, JsonResponse
    from django.urls import path
    from django.views.decorators.csrf import csrf_exempt

    
    table = schema.plural
    field_names = queryable_fields(schema)
    input_fields = writable_fields(schema)
    lookup_field = schema.lookup_field
    entity_name = schema.name
    entity_audit = schema.audit
    supports_soft_delete = schema.soft_delete
    model_current_user_field = schema.current_user_field
    patterns = []

    def _check_auth(request, operation):
        """Returns (user, role, error_response). error_response is None if access granted."""
        user, role, status = access.authorize(request, schema, operation)
        return user, role, _refused(request, status) if status else None

    def _get_scope(user, role):
        """The values a record must have for this user ({} for no restriction)."""
        return access.scope(user, role, schema)

    def _get_performer(user):
        if auth_backend is None or user is None:
            return ""
        return auth_backend.get_user_identifier(user)

    def _record(action: str, record: dict, user, old: dict | None = None) -> None:
        record_write(
            schema, action, record, old=old, by=_get_performer(user),
            audit=audit_log, webhook=webhook, metrics=metrics,
        )

    def _broadcast(action: str, record: dict) -> None:
        from flashapi.features.websocket import EVENT_MAP, broadcast_event
        event_type = EVENT_MAP.get(action)
        if event_type:
            broadcast_event(entity_name, event_type, **access.event(schema, action, record))

    # --- List + Create ---
    if "list" in schema.permissions or "create" in schema.permissions:

        def collection_view(request, _table=table, _fields=field_names, _schema=schema,
                            _input=input_fields, _lookup=lookup_field):
            if request.method == "GET" and "list" in _schema.permissions:
                user, role, err = _check_auth(request, "list")
                if err:
                    return err

                params = dict(request.GET)
                params = {k: v[0] if isinstance(v, list) else v for k, v in params.items()}
                try:
                    page = max(0, int(params.get("page", 0)))
                    size = max(1, min(100, int(params.get("size", 20))))
                except (ValueError, TypeError):
                    return _problem(request, "Invalid page or size parameter", 400, "INVALID_PARAMETER")
                sort = params.get("sort")
                search = params.get("search")
                deleted_param = params.get("deleted", "false").lower() == "true"
                fields_param = params.get("fields")  # Field selection: ?fields=id,name,price

                only_deleted = deleted_param and supports_soft_delete
                items = storage.cached_list_all(_table, only_deleted=only_deleted)

                scope_filter = _get_scope(user, role)
                if scope_filter:
                    items = [i for i in items if all(i.get(k) == v for k, v in scope_filter.items())]

                items = apply_filters(items, params, _fields)
                if search and metrics:
                    metrics.record("SEARCH", entity_name)
                items = apply_search(items, search, _fields)
                items = apply_sorting(items, sort, _fields)
                page_items, total = paginate(items, page, size)
                page_items = [filter_response(item, _schema) for item in page_items]

                # Apply field selection if ?fields parameter provided
                if fields_param:
                    field_list = [f.strip() for f in fields_param.split(",")]
                    page_items = [select_fields(item, field_list, _schema) for item in page_items]

                if metrics:
                    metrics.record("READ", entity_name)
                return JsonResponse(
                    create_list_response(page_items, total, page, size, formatter),
                )

            if request.method == "POST" and "create" in _schema.permissions:
                user, role, err = _check_auth(request, "create")
                if err:
                    return err

                try:
                    body = json.loads(request.body)
                except (json.JSONDecodeError, ValueError):
                    return _problem(request, "Invalid JSON body", 400, "MALFORMED_BODY")
                data = {k: v for k, v in body.items() if k in _input}

                scope_filter = _get_scope(user, role)
                if scope_filter:
                    data.update(scope_filter)

                # Auto-inject current user if current_user_field specified
                if model_current_user_field and user and auth_backend:
                    user_id = auth_backend.get_owner_id(user)
                    if user_id is not None:
                        # For ForeignKey fields, Django expects field_id
                        # For non-FK fields, use field directly
                        # Try FK syntax first (most common case)
                        try:
                            storage._model._meta.get_field(model_current_user_field)
                            field = storage._model._meta.get_field(model_current_user_field)
                            if field.many_to_one:  # ForeignKey
                                data[f"{model_current_user_field}_id"] = user_id
                            else:
                                data[model_current_user_field] = user_id
                        except Exception:
                            # Fallback: assume FK
                            data[f"{model_current_user_field}_id"] = user_id

                refused = missing_fields(_schema, data)
                if refused:
                    return _problem(request, "Validation failed", 400, "VALIDATION_FAILED", details=refused)

                if not access.references_allowed(user, role, _schema, data):
                    return _bad_reference(request)

                item = storage.create(_table, data)
                _record("CREATE", item, user)
                _broadcast("CREATE", item)
                item = filter_response(item, _schema)
                return JsonResponse(create_item_response(item, formatter), status=201)

            return _problem(request, "Method not allowed", 405, "OPERATION_NOT_ALLOWED")

        patterns.append(path(f"{table}/", csrf_exempt(collection_view), name=f"{table}_collection"))

    # --- Bulk create ---
    if "create" in schema.permissions:

        def bulk_create_view(request, _table=table, _input=input_fields, _schema=schema):
            if request.method != "POST":
                return _problem(request, "Method not allowed", 405, "OPERATION_NOT_ALLOWED")

            user, role, err = _check_auth(request, "create")
            if err:
                return err

            try:
                body = json.loads(request.body)
            except (json.JSONDecodeError, ValueError):
                return _problem(request, "Invalid JSON body", 400, "MALFORMED_BODY")
            if not isinstance(body, list):
                return _problem(request, "Request body must be a JSON array", 400, "LIST_EXPECTED")
            if len(body) > MAX_BULK_ITEMS:
                return _too_many(request)

            scope_filter = _get_scope(user, role)
            succeeded = 0
            failed = 0
            results = []
            written = []
            for item_data in body:
                try:
                    data = {k: v for k, v in item_data.items() if k in _input}
                    if scope_filter:
                        data.update(scope_filter)
                    if not access.references_allowed(user, role, _schema, data):
                        failed += 1
                        continue
                    item = storage.create(_table, data)
                    written.append((item, None))
                    item = filter_response(item, _schema)
                    results.append(item)
                    succeeded += 1
                except Exception:
                    failed += 1
            for record, old in written:
                _record("CREATE", record, user, old=old)
                _broadcast("CREATE", record)
            return JsonResponse({
                "data": results,
                "meta": {"total": len(body), "succeeded": succeeded, "failed": failed},
            }, status=201)

        def bulk_view(request, _table=table, _input=input_fields, _schema=schema, _lf=lookup_field):
            if request.method == "POST":
                return bulk_create_view(request)
            if request.method == "PUT":
                user, role, err = _check_auth(request, "update")
                if err:
                    return err

                try:
                    body = json.loads(request.body)
                except (json.JSONDecodeError, ValueError):
                    return _problem(request, "Invalid JSON body", 400, "MALFORMED_BODY")
                if not isinstance(body, list):
                    return _problem(request, "Request body must be a JSON array", 400, "LIST_EXPECTED")
                if len(body) > MAX_BULK_ITEMS:
                    return _too_many(request)

                scope_filter = _get_scope(user, role)
                succeeded = 0
                failed = 0
                results = []
                written = []
                for item_data in body:
                    try:
                        item_id = item_data.get(_lf)
                        if item_id is None:
                            failed += 1
                            continue
                        existing = storage.get(_table, item_id, lookup_field=_lf)
                        if existing is None:
                            failed += 1
                            continue
                        if scope_filter and not all(existing.get(k) == v for k, v in scope_filter.items()):
                            failed += 1
                            continue
                        data = {k: v for k, v in item_data.items() if k in _input and k != _lf}
                        data = access.writable_on_update(user, role, _schema, data)
                        if not access.references_allowed(user, role, _schema, data):
                            failed += 1
                            continue
                        item = storage.update(_table, item_id, data, lookup_field=_lf) if data else existing
                        if item:
                            written.append((item, existing))
                            item = filter_response(item, _schema)
                            results.append(item)
                            succeeded += 1
                        else:
                            failed += 1
                    except Exception:
                        failed += 1
                for record, old in written:
                    _record("UPDATE", record, user, old=old)
                    _broadcast("UPDATE", record)
                return JsonResponse({
                    "data": results,
                    "meta": {"total": len(body), "succeeded": succeeded, "failed": failed},
                }, status=200)

            if request.method == "DELETE":
                user, role, err = _check_auth(request, "delete")
                if err:
                    return err

                try:
                    body = json.loads(request.body)
                except (json.JSONDecodeError, ValueError):
                    return _problem(request, "Invalid JSON body", 400, "MALFORMED_BODY")
                if not isinstance(body, list):
                    return _problem(request, "Request body must be a JSON array", 400, "LIST_EXPECTED")
                if len(body) > MAX_BULK_ITEMS:
                    return _too_many(request)

                scope_filter = _get_scope(user, role)
                succeeded = 0
                failed = 0
                written = []
                for item_id in body:
                    try:
                        existing = storage.get(_table, item_id, lookup_field=_lf)
                        if existing is None:
                            failed += 1
                            continue
                        if scope_filter and not all(existing.get(k) == v for k, v in scope_filter.items()):
                            failed += 1
                            continue
                        deleted = storage.delete(_table, item_id, soft=supports_soft_delete, lookup_field=_lf)
                        if deleted:
                            written.append((existing, None))
                            succeeded += 1
                        else:
                            failed += 1
                    except Exception:
                        failed += 1
                for record, old in written:
                    _record("DELETE", record, user, old=old)
                    _broadcast("DELETE", record)
                return JsonResponse({
                    "data": [],
                    "meta": {"total": len(body), "succeeded": succeeded, "failed": failed},
                }, status=200)

            return _problem(request, "Method not allowed", 405, "OPERATION_NOT_ALLOWED")

        patterns.append(path(f"{table}/bulk/", csrf_exempt(bulk_view), name=f"{table}_bulk"))

    elif "update" in schema.permissions or "delete" in schema.permissions:
        def bulk_view(request, _table=table, _input=input_fields, _schema=schema, _lf=lookup_field):
            if request.method == "PUT" and "update" in schema.permissions:
                user, role, err = _check_auth(request, "update")
                if err:
                    return err

                try:
                    body = json.loads(request.body)
                except (json.JSONDecodeError, ValueError):
                    return _problem(request, "Invalid JSON body", 400, "MALFORMED_BODY")
                if not isinstance(body, list):
                    return _problem(request, "Request body must be a JSON array", 400, "LIST_EXPECTED")
                if len(body) > MAX_BULK_ITEMS:
                    return _too_many(request)

                scope_filter = _get_scope(user, role)
                succeeded = 0
                failed = 0
                results = []
                written = []
                for item_data in body:
                    try:
                        item_id = item_data.get(_lf)
                        if item_id is None:
                            failed += 1
                            continue
                        existing = storage.get(_table, item_id, lookup_field=_lf)
                        if existing is None:
                            failed += 1
                            continue
                        if scope_filter and not all(existing.get(k) == v for k, v in scope_filter.items()):
                            failed += 1
                            continue
                        data = {k: v for k, v in item_data.items() if k in _input and k != _lf}
                        data = access.writable_on_update(user, role, _schema, data)
                        if not access.references_allowed(user, role, _schema, data):
                            failed += 1
                            continue
                        item = storage.update(_table, item_id, data, lookup_field=_lf) if data else existing
                        if item:
                            written.append((item, existing))
                            item = filter_response(item, _schema)
                            results.append(item)
                            succeeded += 1
                        else:
                            failed += 1
                    except Exception:
                        failed += 1
                for record, old in written:
                    _record("UPDATE", record, user, old=old)
                    _broadcast("UPDATE", record)
                return JsonResponse({
                    "data": results,
                    "meta": {"total": len(body), "succeeded": succeeded, "failed": failed},
                }, status=200)

            if request.method == "DELETE" and "delete" in schema.permissions:
                user, role, err = _check_auth(request, "delete")
                if err:
                    return err

                try:
                    body = json.loads(request.body)
                except (json.JSONDecodeError, ValueError):
                    return _problem(request, "Invalid JSON body", 400, "MALFORMED_BODY")
                if not isinstance(body, list):
                    return _problem(request, "Request body must be a JSON array", 400, "LIST_EXPECTED")
                if len(body) > MAX_BULK_ITEMS:
                    return _too_many(request)

                scope_filter = _get_scope(user, role)
                succeeded = 0
                failed = 0
                written = []
                for item_id in body:
                    try:
                        existing = storage.get(_table, item_id, lookup_field=_lf)
                        if existing is None:
                            failed += 1
                            continue
                        if scope_filter and not all(existing.get(k) == v for k, v in scope_filter.items()):
                            failed += 1
                            continue
                        deleted = storage.delete(_table, item_id, soft=supports_soft_delete, lookup_field=_lf)
                        if deleted:
                            written.append((existing, None))
                            succeeded += 1
                        else:
                            failed += 1
                    except Exception:
                        failed += 1
                for record, old in written:
                    _record("DELETE", record, user, old=old)
                    _broadcast("DELETE", record)
                return JsonResponse({
                    "data": [],
                    "meta": {"total": len(body), "succeeded": succeeded, "failed": failed},
                }, status=200)

            return _problem(request, "Method not allowed", 405, "OPERATION_NOT_ALLOWED")

        patterns.append(path(f"{table}/bulk/", csrf_exempt(bulk_view), name=f"{table}_bulk"))

    # --- Import ---
    if schema.importable and "create" in schema.permissions:
        from django.http import HttpResponse

        def import_refused(request, e: importing.ImportRefused):
            return _problem(request, e.message, e.status, e.code)

        def import_template_view(request, _table=table):
            if request.method != "GET":
                return _problem(request, "Method not allowed", 405, "OPERATION_NOT_ALLOWED")
            _, _, err = _check_auth(request, "create")
            if err:
                return err
            fmt = request.GET.get("format", "csv").lower()
            try:
                content, content_type = importing.template(schema, fmt)
            except importing.ImportRefused as e:
                return import_refused(request, e)
            response = HttpResponse(content, content_type=content_type)
            response["Content-Disposition"] = f'attachment; filename="{_table}-template.{fmt}"'
            return response

        def import_view(request):
            if request.method != "POST":
                return _problem(request, "Method not allowed", 405, "OPERATION_NOT_ALLOWED")
            user, _, err = _check_auth(request, "create")
            if err:
                return err
            upload = request.FILES.get("file")
            try:
                status, body, content_type = importing.handle(
                    operations, schema, user, None if upload is None else upload.read(),
                    "" if upload is None else upload.name or "", request.GET,
                )
            except importing.ImportRefused as e:
                return import_refused(request, e)
            return HttpResponse(body, status=status, content_type=content_type)

        patterns.append(path(f"{table}/import/template/", import_template_view, name=f"{table}_import_template"))
        patterns.append(path(f"{table}/import/", csrf_exempt(import_view), name=f"{table}_import"))

    # --- Export ---
    if "list" in schema.permissions:
        from flashapi.features.export import CONTENT_TYPES, EXPORTERS

        def export_view(request, _table=table, _schema=schema):
            if request.method != "GET":
                return _problem(request, "Method not allowed", 405, "OPERATION_NOT_ALLOWED")

            user, role, err = _check_auth(request, "export")
            if err:
                return err

            fmt = request.GET.get("format", "csv").lower()
            if fmt not in EXPORTERS:
                return _problem(request, f"Unsupported format: {fmt}. Use csv, xlsx, or pdf", 400, "FORMAT_UNAVAILABLE")
            items = storage.list_all(_table)

            scope_filter = _get_scope(user, role)
            if scope_filter:
                items = [i for i in items if all(i.get(k) == v for k, v in scope_filter.items())]

            all_fields = sorted(export_fields(_schema))
            requested = request.GET.get("fields", "")
            if requested:
                fields = [f for f in requested.split(",") if f in all_fields]
                if not fields:
                    return _problem(request, f"No valid fields. Available: {', '.join(all_fields)}", 400, "INVALID_PARAMETER")
            else:
                fields = all_fields
            try:
                content = EXPORTERS[fmt](items, fields)
            except ImportError as e:
                return _problem(request, str(e), 400, "FORMAT_UNAVAILABLE")
            response = HttpResponse(content, content_type=CONTENT_TYPES[fmt])
            response["Content-Disposition"] = f'attachment; filename="{_table}.{fmt}"'
            return response

        patterns.append(path(f"{table}/export/", export_view, name=f"{table}_export"))

    # --- Detail (read, update, delete) ---
    if any(op in schema.permissions for op in ["read", "update", "delete"]):

        def detail_view(request, item_id, _table=table, _fields=field_names, _schema=schema,
                        _input=input_fields, _lookup=lookup_field):
            if request.method == "GET" and "read" in _schema.permissions:
                user, role, err = _check_auth(request, "read")
                if err:
                    return err

                item = storage.cached_get(_table, item_id, lookup_field=_lookup)
                if item is None:
                    return _problem(request, "Not found", 404, "NOT_FOUND")

                scope_filter = _get_scope(user, role)
                if scope_filter and not all(item.get(k) == v for k, v in scope_filter.items()):
                    return _problem(request, "Not found", 404, "NOT_FOUND")

                item = filter_response(item, _schema)

                # Apply field selection if ?fields parameter provided
                fields_param = request.GET.get("fields")
                if fields_param:
                    field_list = [f.strip() for f in fields_param.split(",")]
                    item = select_fields(item, field_list, _schema)

                return JsonResponse(create_item_response(item, formatter))

            if request.method == "PUT" and "update" in _schema.permissions:
                user, role, err = _check_auth(request, "update")
                if err:
                    return err

                try:
                    body = json.loads(request.body)
                except (json.JSONDecodeError, ValueError):
                    return _problem(request, "Invalid JSON body", 400, "MALFORMED_BODY")

                old_item = storage.get(_table, item_id, lookup_field=_lookup)
                if old_item is None:
                    return _problem(request, "Not found", 404, "NOT_FOUND")

                scope_filter = _get_scope(user, role)
                if scope_filter and not all(old_item.get(k) == v for k, v in scope_filter.items()):
                    return _problem(request, "Not found", 404, "NOT_FOUND")

                data = {k: v for k, v in body.items() if k in _input}
                data = access.writable_on_update(user, role, _schema, data)
                if not access.references_allowed(user, role, _schema, data):
                    return _bad_reference(request)
                item = storage.update(_table, item_id, data, lookup_field=_lookup) if data else old_item
                if item is None:
                    return _problem(request, "Not found", 404, "NOT_FOUND")
                _record("UPDATE", item, user, old=old_item)
                _broadcast("UPDATE", item)
                item = filter_response(item, _schema)
                return JsonResponse(create_item_response(item, formatter))

            if request.method == "DELETE" and "delete" in _schema.permissions:
                user, role, err = _check_auth(request, "delete")
                if err:
                    return err

                existing = storage.get(_table, item_id, lookup_field=_lookup)
                if existing is None:
                    return _problem(request, "Not found", 404, "NOT_FOUND")

                scope_filter = _get_scope(user, role)
                if scope_filter and not all(existing.get(k) == v for k, v in scope_filter.items()):
                    return _problem(request, "Not found", 404, "NOT_FOUND")

                deleted = storage.delete(_table, item_id, soft=supports_soft_delete, lookup_field=_lookup)
                if not deleted:
                    return _problem(request, "Not found", 404, "NOT_FOUND")
                _record("DELETE", existing, user)
                _broadcast("DELETE", existing)
                return HttpResponse(status=204)

            return _problem(request, "Method not allowed", 405, "OPERATION_NOT_ALLOWED")

        if lookup_field == "id":
            patterns.append(path(f"{table}/<int:item_id>/", csrf_exempt(detail_view), name=f"{table}_detail"))
        else:
            patterns.append(path(f"{table}/<str:item_id>/", csrf_exempt(detail_view), name=f"{table}_detail"))

    # --- Restore (only if soft_delete) ---
    if "delete" in schema.permissions and supports_soft_delete:

        def restore_view(request, item_id, _table=table, _lookup=lookup_field):
            if request.method != "POST":
                return _problem(request, "Method not allowed", 405, "OPERATION_NOT_ALLOWED")

            user, role, err = _check_auth(request, "delete")
            if err:
                return err

            record = access.may_restore(user, role, schema, item_id, _lookup)
            if record is None:
                return _refused(request, 404)
            restored = storage.restore(_table, item_id, lookup_field=_lookup)
            if not restored:
                return _problem(request, "Not found", 404, "NOT_FOUND")
            _broadcast("RESTORE", record)
            return HttpResponse(status=204)

        if lookup_field == "id":
            patterns.append(path(f"{table}/<int:item_id>/restore/", csrf_exempt(restore_view), name=f"{table}_restore"))
        else:
            patterns.append(path(f"{table}/<str:item_id>/restore/", csrf_exempt(restore_view), name=f"{table}_restore"))

    # --- History (only if audit) ---
    if "read" in schema.permissions and entity_audit:

        def history_view(request, item_id, _table=table, _entity=entity_name, _audit=audit_log):
            if request.method != "GET":
                return _problem(request, "Method not allowed", 405, "OPERATION_NOT_ALLOWED")

            user, role, err = _check_auth(request, "read")
            if err:
                return err

            if _audit is None:
                return _problem(request, "Audit not enabled", 404, "FEATURE_DISABLED")
            history = access.history(user, role, schema, item_id, _audit)
            if history is None:
                return _refused(request, 404)
            return JsonResponse({"data": history}, safe=False)

        if lookup_field == "id":
            patterns.append(path(f"{table}/<int:item_id>/history/", history_view, name=f"{table}_history"))
        else:
            patterns.append(path(f"{table}/<str:item_id>/history/", history_view, name=f"{table}_history"))

    return patterns


def _create_health_views():
    """Create health check views for production monitoring."""
    from django.http import JsonResponse
    from django.urls import path

    health_check = get_health_check()

    def liveness_view(request):
        """Liveness probe — is the application running?"""
        return JsonResponse(health_check.liveness())

    def readiness_view(request):
        """Readiness probe — is the application ready to serve traffic?"""
        data, status_code = health_check.readiness()
        return JsonResponse(data, status=status_code)

    # Register database check for Django ORM
    def check_database():
        try:
            from django.db import connection
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
            return True
        except Exception:
            return False

    health_check.register_check("database", check_database)
    health_check.mark_ready()

    return [
        path("health/", liveness_view, name="health_liveness"),
        path("ready/", readiness_view, name="health_readiness"),
    ]
