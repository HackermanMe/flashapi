from __future__ import annotations

from typing import TYPE_CHECKING

from flashapi.core import importing
from flashapi.core.access import MAX_BULK_ITEMS, Access, queryable_fields, same_origin
from flashapi.core.custom_routes import (
    CustomRoute,
    custom_routes_to_openapi_paths,
    discover_flask_views,
)
from flashapi.core.effects import record_write
from flashapi.core.operations import FlashAPIError, FlashOperations
from flashapi.core.problem import MEDIA_TYPE, problem
from flashapi.core.relations import find_expandable_fields, resolve_relations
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
from flashapi.features.idempotency import Idempotency, IdempotencyStore
from flashapi.inspectors import inspect_model
from flashapi.storage.auto import AutoStorage
from flashapi.storage.cached import CachedStorage
from flashapi.storage.sqlalchemy import SQLAlchemyStorage

if TYPE_CHECKING:
    from collections.abc import Callable

DEFAULT_BASE_PATH = "/api"


def register_models(
    app,
    models: list[type | Model],
    *,
    engine=None,
    base_path: str = DEFAULT_BASE_PATH,
    custom_routes: list[CustomRoute] | None = None,
    database: str = "flashapi.db",
    docs: bool = True,
    formatter: Callable | None = None,
    webhook_urls: list[str] | None = None,
    rate_limit: int | None = None,
    rate_window: int = 60,
    auth_backend=None,
    trusted_origins: list[str] | None = None,
    idempotency: bool | IdempotencyStore = False,
) -> FlashOperations:
    """Register models on an existing Flask app. Returns the operations to use them from your own code."""
    from flask import Blueprint

    session_factory = None
    if engine is not None:
        from sqlalchemy.orm import sessionmaker
        session_factory = sessionmaker(bind=engine)

    auto_storage = AutoStorage(database) if engine is None else None
    blueprint = Blueprint("flashapi", __name__, url_prefix=base_path)
    all_schemas: list[ModelSchema] = []
    storages: dict[str, any] = {}
    access = Access(auth_backend, trusted_origins)
    expandables: list = []

    # Audit
    audit_log = None
    if auto_storage:
        from flashapi.features.audit import AuditLog
        audit_log = AuditLog(auto_storage._conn)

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
    operations = FlashOperations(access, audit=audit_log, webhook=webhook, metrics=metrics)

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

        from flashapi.core.schema import validate_soft_delete
        validate_soft_delete(wrapper.model_class, wrapper.soft_delete)

        is_sa = hasattr(wrapper.model_class, "__table__") and hasattr(wrapper.model_class, "__tablename__")

        if is_sa and session_factory is not None:
            storage = SQLAlchemyStorage(session_factory, wrapper.model_class)
        else:
            auto_storage.ensure_table(schema, soft_delete=schema.soft_delete)
            storage = auto_storage

        schema.cache_ttl = wrapper.cache_ttl
        schema.importable, schema.import_max_rows = wrapper.importable, wrapper.import_max_rows
        storage = CachedStorage(storage, schema.cache_ttl)
        access.register(schema, storage)
        operations.register(schema, wrapper.model_class)
        storages[schema.plural] = storage
        all_schemas.append(schema)
        expandable: dict = {}
        expandables.append((schema, expandable))

        metrics.register_entity(
            schema.name,
            soft_delete=schema.soft_delete,
            audit=schema.audit,
            webhook=bool(webhook_urls),
            rate_limited=bool(rate_limit),
            multi_tenant=schema.scope in ("tenant", "both"),
        )

        _create_flask_routes(
            blueprint, schema, storage, formatter, expandable, schema,
            audit_log=audit_log, webhook=webhook, metrics=metrics,
            auth_backend=auth_backend, access=access, operations=operations,
        )

    parent_to_children = resolve_relations(all_schemas)
    # Relations are only known once every model is: fill what the routes already hold
    for schema, expandable in expandables:
        expandable.update(find_expandable_fields(schema))
    for parent_plural, relations in parent_to_children.items():
        for relation in relations:
            _create_nested_route(
                blueprint, access, parent_plural, relation.target_plural, relation.foreign_key, formatter,
            )

    # Dashboard
    _add_dashboard_routes(blueprint, metrics, webhook, access)

    # WebSocket
    _add_websocket_route(app, base_path, auth_backend, trusted_origins)

    # Rate limit middleware
    if rate_limiter:
        _add_rate_limit_middleware(app, rate_limiter)

    guard = Idempotency.from_option(idempotency, auth_backend)
    if guard:  # after the rate limiter: a refused request reserves nothing
        _add_idempotency_hooks(app, guard, base_path)

    if docs:
        _add_docs_routes(blueprint, all_schemas, custom_routes or [], flask_app=app)

    _add_api_root_route(blueprint, all_schemas, base_path, docs)
    _add_health_routes(app, session_factory)

    _add_error_handlers(app, base_path)
    app.register_blueprint(blueprint)
    return operations


def _add_websocket_route(app, base_path: str, auth_backend=None, origins=None) -> None:
    """Add WebSocket endpoint via flask-sock (optional dependency)."""
    try:
        from flask_sock import Sock
    except ImportError:
        return

    import json

    from flask import request

    from flashapi.features.websocket import get_hub

    sock = Sock(app)

    class _FlaskConnection:
        def __init__(self, ws) -> None:
            self._ws = ws

        def send_message(self, message: str) -> None:
            self._ws.send(message)

        def __hash__(self):
            return id(self._ws)

        def __eq__(self, other):
            return isinstance(other, _FlaskConnection) and self._ws is other._ws

    @sock.route(f"{base_path}/ws")
    def websocket_endpoint(ws) -> None:
        if not same_origin(request.headers.get("Origin"), request.host, origins):
            ws.close(1008)
            return
        hub = get_hub()
        conn = _FlaskConnection(ws)
        try:
            conn.user = auth_backend.authenticate(request) if auth_backend else None
        except Exception:
            conn.user = None  # this backend cannot read a WebSocket: protected events stay private
        try:
            while True:
                text = ws.receive()
                if text is None:
                    break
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
        except Exception:
            pass
        finally:
            hub.remove_connection(conn)


def _add_api_root_route(blueprint, schemas: list[ModelSchema], base_path: str, docs: bool) -> None:
    from flask import jsonify, request

    @blueprint.route("/", endpoint="flashapi_root")
    def api_root():
        base = request.url_root.rstrip("/") + base_path
        if not base.endswith("/"):
            base += "/"
        resources = {s.plural: base + s.plural + "/" for s in schemas}
        links = {}
        if docs:
            links["docs"] = base + "docs/"
            links["openapi"] = base + "openapi.json"
        links["dashboard"] = base + "dashboard/"
        return jsonify({"resources": resources, "links": links})


def _add_rate_limit_middleware(app, rate_limiter) -> None:
    from flask import g, request

    @app.before_request
    def _check_rate_limit():
        client_ip = request.remote_addr or "unknown"
        allowed, remaining, reset = rate_limiter.check(client_ip)
        if not allowed:
            response = _problem("Rate limit exceeded", 429, "RATE_LIMITED", retryAfter=reset)
            response.headers["X-RateLimit-Limit"] = str(rate_limiter.limit)
            response.headers["X-RateLimit-Remaining"] = "0"
            response.headers["X-RateLimit-Reset"] = str(reset)
            return response
        g.flash_rate = (remaining, reset)
        return None

    @app.after_request
    def _add_rate_limit_headers(response):
        if "flash_rate" in g:  # a refused request already carries its headers
            remaining, reset = g.flash_rate
            response.headers["X-RateLimit-Limit"] = str(rate_limiter.limit)
            response.headers["X-RateLimit-Remaining"] = str(remaining)
            response.headers["X-RateLimit-Reset"] = str(reset)
        return response


def _add_idempotency_hooks(app, guard: Idempotency, base_path: str) -> None:
    from flask import Response, g, request

    @app.before_request
    def _check_idempotency_key():
        if not request.path.startswith(base_path + "/") or not guard.applies(request.method, request.headers):
            return None
        path = request.full_path.rstrip("?")
        answer, g.flash_idempotency = guard.begin(request, request.method, path, request.get_data())
        if answer:
            status, body, headers = answer
            return Response(body, status=status, headers=headers)
        return None

    @app.after_request
    def _keep_idempotent_response(response):
        ticket = g.pop("flash_idempotency", None)
        if ticket:
            guard.finish(ticket, response.status_code, response.get_data(as_text=True), response.content_type)
        return response

    @app.teardown_request
    def _release_idempotency_key(_error):
        ticket = g.pop("flash_idempotency", None)
        if ticket:  # the request died before it could answer
            guard.finish(ticket, 500, "")


def _add_error_handlers(app, base_path: str) -> None:
    """Unknown routes, wrong methods and crashes of the API are problems too. Other routes keep Flask's."""
    import logging

    from flask import request
    from werkzeug.exceptions import HTTPException

    def mine() -> bool:
        return request.path.startswith(base_path + "/")

    @app.errorhandler(HTTPException)
    def refused(error):
        if not mine():
            return error
        code = {405: "OPERATION_NOT_ALLOWED"}.get(error.code)
        return _problem(error.description or error.name, error.code, code)

    @app.errorhandler(FlashAPIError)
    def refused_by_operations(error):
        return _problem(error.message, error.status, error.code, **error.extra)

    @app.errorhandler(Exception)
    def crashed(error):
        if isinstance(error, HTTPException) or not mine():
            raise error
        logging.getLogger("flashapi").exception("Unhandled error on %s", request.path, exc_info=error)
        return _problem("Internal server error", 500, "INTERNAL_ERROR")


def _problem(message: str, status: int, code: str | None = None, **extra):
    import json

    from flask import current_app, request

    body = problem(message, status, code, instance=request.path, headers=request.headers, **extra)
    return current_app.response_class(json.dumps(body), status=status, mimetype=MEDIA_TYPE)


def _refused(status: int):
    message, code = {
        401: ("Authentication required", "AUTHENTICATION_REQUIRED"),
        403: ("Forbidden", "ACCESS_DENIED"),
        404: ("Not found", "NOT_FOUND"),
    }[status]
    return _problem(message, status, code)


def _bad_reference():
    return _problem("Unknown reference", 400, "UNKNOWN_REFERENCE")


def _too_many():
    return _problem(f"At most {MAX_BULK_ITEMS} items per request", 413, "TOO_MANY_ITEMS")


def _add_dashboard_routes(blueprint, metrics, webhook, access) -> None:
    from flask import Response, jsonify, request

    from flashapi.features.dashboard import DASHBOARD_HTML

    @blueprint.route("/dashboard", methods=["GET"], endpoint="flashapi_dashboard")
    def dashboard_html():
        return Response(DASHBOARD_HTML, content_type="text/html")

    @blueprint.route("/dashboard/metrics.json", methods=["GET"], endpoint="flashapi_dashboard_metrics")
    def dashboard_metrics():
        status = access.dashboard_status(request)
        if status:
            return _refused(status)
        return jsonify(metrics.get_metrics(webhook))


def _add_docs_routes(blueprint, schemas: list[ModelSchema], custom_routes: list[CustomRoute], flask_app=None) -> None:
    from flask import Response, jsonify

    openapi_spec = generate_openapi_schema(schemas)

    if custom_routes:
        custom_paths = custom_routes_to_openapi_paths(custom_routes)
        openapi_spec["paths"].update(custom_paths)

    _discovered = {"done": False}

    @blueprint.route("/openapi.json", methods=["GET"], endpoint="flashapi_openapi")
    def openapi_json():
        if not _discovered["done"] and flask_app is not None:
            discovered = discover_flask_views(flask_app)
            openapi_spec["paths"].update(discovered)
            _discovered["done"] = True
        return jsonify(openapi_spec)

    @blueprint.route("/docs", methods=["GET"], endpoint="flashapi_docs")
    def docs_ui():
        html = get_swagger_html(title="FlashAPI", openapi_url="/api/openapi.json")
        return Response(html, content_type="text/html")


def _create_nested_route(blueprint, access, parent_plural, child_plural, foreign_key, formatter) -> None:
    from flask import jsonify, request

    parent = access.schemas[parent_plural]
    child = access.schemas[child_plural]

    @blueprint.route(
        f"/{parent_plural}/<int:parent_id>/{child_plural}",
        methods=["GET"],
        endpoint=f"{parent_plural}_{child_plural}_nested",
    )
    def nested_list(parent_id, _cp=child_plural, _fk=foreign_key):
        user, role, status = access.authorize(request, parent, "read")
        if status:
            return _refused(status)
        if access.readable(user, role, parent, parent_id) is None:
            return _problem("Parent not found", 404, "NOT_FOUND")
        user, role, status = access.authorize(request, child, "list")
        if status:
            return _refused(status)

        scope = access.scope(user, role, child)
        items = [
            i for i in access.storages[_cp].list_all(_cp)
            if i.get(_fk) == parent_id and all(i.get(k) == v for k, v in scope.items())
        ]

        try:
            page = max(0, int(request.args.get("page", 0)))
            size = max(1, min(100, int(request.args.get("size", 20))))
        except (ValueError, TypeError):
            return _problem("Invalid page or size parameter", 400, "INVALID_PARAMETER")

        fields = queryable_fields(child)
        items = apply_search(items, request.args.get("search"), fields)
        items = apply_sorting(items, request.args.get("sort"), fields)

        page_items, total = paginate(items, page, size)
        page_items = [filter_response(item, child) for item in page_items]
        return jsonify(create_list_response(page_items, total, page, size, formatter))


def _expand_items(request, items, expand_param, expandable, access):
    expand_fields = [f.strip() for f in expand_param.split(",")]
    expanded_items = []

    for item in items:
        item_copy = dict(item)
        for field_name in expand_fields:
            fk_value = item_copy.get(f"{field_name}_id")
            if field_name in expandable and fk_value is not None:
                related = access.related(request, expandable[field_name], fk_value)
                if related:
                    item_copy[field_name] = related
        expanded_items.append(item_copy)

    return expanded_items


def _create_flask_routes(
    blueprint,
    schema: ModelSchema,
    storage,
    formatter: Callable | None,
    expandable: dict,
    model_schema: ModelSchema,
    *,
    audit_log=None,
    webhook=None,
    metrics=None,
    auth_backend=None,
    access=None,
    operations=None,
) -> None:
    from flask import current_app, jsonify, request

    table = schema.plural
    field_names = queryable_fields(schema)
    input_fields = writable_fields(model_schema)
    lookup_field = schema.lookup_field
    supports_soft_delete = schema.soft_delete
    entity_audit = schema.audit
    entity_name = schema.name

    id_converter = "int" if lookup_field == "id" else "string"

    def _check_auth(operation):
        """Returns (user, role, error_response). error_response is None if access granted."""
        user, role, status = access.authorize(request, schema, operation)
        return user, role, _refused(status) if status else None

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

    if "list" in schema.permissions:
        @blueprint.route(f"/{table}", methods=["GET"], endpoint=f"{table}_list")
        def list_items(_table=table, _fields=field_names, _exp=expandable, _schema=model_schema,
                       _metrics=metrics):
            user, role, err = _check_auth("list")
            if err:
                return err

            deleted_param = request.args.get("deleted", "false").lower() == "true"
            only_deleted = deleted_param and supports_soft_delete
            items = storage.cached_list_all(_table, only_deleted=only_deleted)

            scope_filter = _get_scope(user, role)
            if scope_filter:
                items = [i for i in items if all(i.get(k) == v for k, v in scope_filter.items())]

            params = dict(request.args)
            try:
                page = max(0, int(params.get("page", 0)))
                size = max(1, min(100, int(params.get("size", 20))))
            except (ValueError, TypeError):
                return _problem("Invalid page or size parameter", 400, "INVALID_PARAMETER")
            sort = params.get("sort")
            search = params.get("search")
            expand = params.get("expand")

            items = apply_filters(items, params, _fields)
            if search and _metrics:
                _metrics.record("SEARCH", entity_name)
            items = apply_search(items, search, _fields)
            items = apply_sorting(items, sort, _fields)
            page_items, total = paginate(items, page, size)

            if expand:
                page_items = _expand_items(request, page_items, expand, _exp, access)

            if _metrics:
                _metrics.record("READ", entity_name)
            page_items = [filter_response(item, _schema) for item in page_items]

            # Apply field selection if ?fields parameter provided
            fields_param = request.args.get("fields")
            if fields_param:
                field_list = [f.strip() for f in fields_param.split(",")]
                page_items = [select_fields(item, field_list, _schema) for item in page_items]

            return jsonify(create_list_response(page_items, total, page, size, formatter))

    if "read" in schema.permissions:
        @blueprint.route(f"/{table}/<{id_converter}:item_id>", methods=["GET"], endpoint=f"{table}_get")
        def get_item(item_id, _table=table, _exp=expandable, _schema=model_schema, _lf=lookup_field):
            user, role, err = _check_auth("read")
            if err:
                return err

            item = storage.cached_get(_table, item_id, lookup_field=_lf)
            if item is None:
                return _problem("Not found", 404, "NOT_FOUND")

            scope_filter = _get_scope(user, role)
            if scope_filter and not all(item.get(k) == v for k, v in scope_filter.items()):
                return _problem("Not found", 404, "NOT_FOUND")

            expand = request.args.get("expand")
            if expand:
                item = _expand_items(request, [item], expand, _exp, access)[0]

            item = filter_response(item, _schema)

            # Apply field selection if ?fields parameter provided
            fields_param = request.args.get("fields")
            if fields_param:
                field_list = [f.strip() for f in fields_param.split(",")]
                item = select_fields(item, field_list, _schema)

            return jsonify(create_item_response(item, formatter))

    if "read" in schema.permissions and entity_audit:
        @blueprint.route(f"/{table}/<{id_converter}:item_id>/history", methods=["GET"], endpoint=f"{table}_history")
        def history_item(item_id, _table=table, _entity=entity_name, _audit=audit_log):
            user, role, err = _check_auth("read")
            if err:
                return err

            if _audit is None:
                return _problem("Audit not enabled", 404, "FEATURE_DISABLED")
            history = access.history(user, role, schema, item_id, _audit)
            if history is None:
                return _refused(404)
            return jsonify({"data": history})

    if "create" in schema.permissions:
        @blueprint.route(f"/{table}", methods=["POST"], endpoint=f"{table}_create")
        def create_item(_table=table, _input=input_fields, _schema=model_schema,
                        _audit=audit_log, _webhook=webhook, _metrics=metrics):
            user, role, err = _check_auth("create")
            if err:
                return err

            body = request.get_json(silent=True)
            if not body:
                return _problem("Request body is required", 400, "MALFORMED_BODY")
            data = {k: v for k, v in body.items() if k in _input}

            scope_filter = _get_scope(user, role)
            if scope_filter:
                data.update(scope_filter)

            refused = missing_fields(_schema, data)
            if refused:
                return _problem("Validation failed", 400, "VALIDATION_FAILED", details=refused)

            if not access.references_allowed(user, role, _schema, data):
                return _bad_reference()

            item = storage.create(_table, data)
            _record("CREATE", item, user)
            _broadcast("CREATE", item)
            item = filter_response(item, _schema)
            return jsonify(create_item_response(item, formatter)), 201

    if "update" in schema.permissions:
        @blueprint.route(f"/{table}/<{id_converter}:item_id>", methods=["PUT"], endpoint=f"{table}_update")
        def update_item(item_id, _table=table, _input=input_fields, _schema=model_schema,
                        _lf=lookup_field, _audit=audit_log, _webhook=webhook, _metrics=metrics):
            user, role, err = _check_auth("update")
            if err:
                return err

            body = request.get_json(silent=True)
            if not body:
                return _problem("Request body is required", 400, "MALFORMED_BODY")

            old_item = storage.get(_table, item_id, lookup_field=_lf)
            if old_item is None:
                return _problem("Not found", 404, "NOT_FOUND")

            scope_filter = _get_scope(user, role)
            if scope_filter and not all(old_item.get(k) == v for k, v in scope_filter.items()):
                return _problem("Not found", 404, "NOT_FOUND")

            data = {k: v for k, v in body.items() if k in _input}
            data = access.writable_on_update(user, role, _schema, data)
            if not access.references_allowed(user, role, _schema, data):
                return _bad_reference()
            item = storage.update(_table, item_id, data, lookup_field=_lf) if data else old_item
            if item is None:
                return _problem("Not found", 404, "NOT_FOUND")
            _record("UPDATE", item, user, old=old_item)
            _broadcast("UPDATE", item)
            item = filter_response(item, _schema)
            return jsonify(create_item_response(item, formatter))

    if "delete" in schema.permissions:
        @blueprint.route(f"/{table}/<{id_converter}:item_id>", methods=["DELETE"], endpoint=f"{table}_delete")
        def delete_item(item_id, _table=table, _lf=lookup_field, _audit=audit_log,
                        _webhook=webhook, _metrics=metrics):
            user, role, err = _check_auth("delete")
            if err:
                return err

            existing = storage.get(_table, item_id, lookup_field=_lf)
            if existing is None:
                return _problem("Not found", 404, "NOT_FOUND")

            scope_filter = _get_scope(user, role)
            if scope_filter and not all(existing.get(k) == v for k, v in scope_filter.items()):
                return _problem("Not found", 404, "NOT_FOUND")

            deleted = storage.delete(_table, item_id, soft=supports_soft_delete, lookup_field=_lf)
            if not deleted:
                return _problem("Not found", 404, "NOT_FOUND")
            _record("DELETE", existing, user)
            _broadcast("DELETE", existing)
            return "", 204

        if supports_soft_delete:
            @blueprint.route(f"/{table}/<{id_converter}:item_id>/restore", methods=["POST"], endpoint=f"{table}_restore")
            def restore_item(item_id, _table=table, _lf=lookup_field):
                user, role, err = _check_auth("delete")
                if err:
                    return err

                record = access.may_restore(user, role, schema, item_id, _lf)
                if record is None:
                    return _refused(404)
                restored = storage.restore(_table, item_id, lookup_field=_lf)
                if not restored:
                    return _problem("Not found", 404, "NOT_FOUND")
                _broadcast("RESTORE", record)
                return "", 204

    if "create" in schema.permissions:
        @blueprint.route(f"/{table}/bulk", methods=["POST"], endpoint=f"{table}_bulk_create")
        def bulk_create(_table=table, _input=input_fields, _schema=model_schema):
            user, role, err = _check_auth("create")
            if err:
                return err

            body = request.get_json(silent=True)
            if not isinstance(body, list):
                return _problem("Request body must be a JSON array", 400, "LIST_EXPECTED")
            if len(body) > MAX_BULK_ITEMS:
                return _too_many()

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
            return jsonify({
                "data": results,
                "meta": {"total": len(body), "succeeded": succeeded, "failed": failed},
            }), 201

    if "update" in schema.permissions:
        @blueprint.route(f"/{table}/bulk", methods=["PUT"], endpoint=f"{table}_bulk_update")
        def bulk_update(_table=table, _input=input_fields, _schema=model_schema, _lf=lookup_field):
            user, role, err = _check_auth("update")
            if err:
                return err

            body = request.get_json(silent=True)
            if not isinstance(body, list):
                return _problem("Request body must be a JSON array", 400, "LIST_EXPECTED")
            if len(body) > MAX_BULK_ITEMS:
                return _too_many()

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
            return jsonify({
                "data": results,
                "meta": {"total": len(body), "succeeded": succeeded, "failed": failed},
            }), 200

    if "delete" in schema.permissions:
        @blueprint.route(f"/{table}/bulk", methods=["DELETE"], endpoint=f"{table}_bulk_delete")
        def bulk_delete(_table=table, _lf=lookup_field, _schema=model_schema):
            user, role, err = _check_auth("delete")
            if err:
                return err

            body = request.get_json(silent=True)
            if not isinstance(body, list):
                return _problem("Request body must be a JSON array", 400, "LIST_EXPECTED")
            if len(body) > MAX_BULK_ITEMS:
                return _too_many()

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
            return jsonify({
                "data": [],
                "meta": {"total": len(body), "succeeded": succeeded, "failed": failed},
            }), 200

    if schema.importable and "create" in schema.permissions:

        def import_refused(e: importing.ImportRefused):
            return _problem(e.message, e.status, e.code)

        @blueprint.route(f"/{table}/import/template", methods=["GET"], endpoint=f"{table}_import_template")
        def import_template(_table=table):
            _, _, err = _check_auth("create")
            if err:
                return err
            fmt = request.args.get("format", "csv").lower()
            try:
                content, content_type = importing.template(schema, fmt)
            except importing.ImportRefused as e:
                return import_refused(e)
            return current_app.response_class(
                content, mimetype=content_type,
                headers={"Content-Disposition": f'attachment; filename="{_table}-template.{fmt}"'},
            )

        @blueprint.route(f"/{table}/import", methods=["POST"], endpoint=f"{table}_import")
        def import_file():
            user, _, err = _check_auth("create")
            if err:
                return err
            upload = request.files.get("file")
            try:
                status, body, content_type = importing.handle(
                    operations, schema, user, None if upload is None else upload.read(),
                    "" if upload is None else upload.filename or "", request.args,
                )
            except importing.ImportRefused as e:
                return import_refused(e)
            return current_app.response_class(body, status=status, mimetype=content_type)

    if "list" in schema.permissions:
        from flashapi.features.export import CONTENT_TYPES, EXPORTERS

        @blueprint.route(f"/{table}/export", methods=["GET"], endpoint=f"{table}_export")
        def export_items(_table=table, _schema=model_schema):
            from flask import Response as FlaskResponse

            user, role, err = _check_auth("export")
            if err:
                return err

            fmt = request.args.get("format", "csv").lower()
            if fmt not in EXPORTERS:
                return _problem(f"Unsupported format: {fmt}. Use csv, xlsx, or pdf", 400, "FORMAT_UNAVAILABLE")
            items = storage.list_all(_table)

            scope_filter = _get_scope(user, role)
            if scope_filter:
                items = [i for i in items if all(i.get(k) == v for k, v in scope_filter.items())]

            all_fields = sorted(export_fields(_schema))
            requested = request.args.get("fields", "")
            if requested:
                fields = [f for f in requested.split(",") if f in all_fields]
                if not fields:
                    return _problem(f"No valid fields. Available: {', '.join(all_fields)}", 400, "INVALID_PARAMETER")
            else:
                fields = all_fields
            try:
                content = EXPORTERS[fmt](items, fields)
            except ImportError as e:
                return _problem(str(e), 400, "FORMAT_UNAVAILABLE")
            return FlaskResponse(
                content,
                mimetype=CONTENT_TYPES[fmt],
                headers={"Content-Disposition": f'attachment; filename="{_table}.{fmt}"'},
            )


def _add_health_routes(app, session_factory) -> None:
    """Add health check endpoints for production monitoring."""
    from flask import jsonify
    health_check = get_health_check()

    @app.route("/health")
    def liveness():
        """Liveness probe — is the application running?"""
        return jsonify(health_check.liveness())

    @app.route("/ready")
    def readiness():
        """Readiness probe — is the application ready to serve traffic?"""
        data, status_code = health_check.readiness()
        return jsonify(data), status_code

    # Register database check if using SQLAlchemy
    if session_factory:
        from sqlalchemy import text

        def check_database():
            try:
                session = session_factory()
                session.execute(text("SELECT 1"))
                session.close()
                return True
            except Exception:
                return False
        health_check.register_check("database", check_database)

    # Mark ready after all routes are registered
    health_check.mark_ready()
