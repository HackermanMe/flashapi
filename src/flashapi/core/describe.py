"""GET {base}/describe: the models as the caller may use them, for an interface that builds itself.

What the caller cannot do is not there: an interface shows what the server would accept.
"""

from __future__ import annotations

from flashapi.core.schema import FieldType, ModelSchema
from flashapi.core.visibility import response_fields, writable_fields
from flashapi.docs.openapi import field_schema

_CRUD = ("list", "read", "create", "update", "delete")


def describe(access, request, *, audited: bool = False, realtime: bool = False) -> dict:
    user = access.auth.authenticate(request) if access.auth is not None else None
    entities = []
    for schema in access.schemas.values():
        operations = _operations(access, schema, user, audited, realtime)
        if operations:
            entities.append({
                "path": schema.plural, "name": schema.name, "key": schema.lookup_field,
                "operations": operations, "fields": _fields(access, schema, user, operations),
            })
    return {"data": entities}


def _operations(access, schema: ModelSchema, user, audited: bool, realtime: bool) -> list[str]:
    allowed = [op for op in _CRUD if op in schema.permissions and access.may(user, schema, op)]
    if "delete" in allowed and schema.soft_delete:
        allowed.append("restore")
    if "read" in allowed and audited and schema.audit:
        allowed.append("history")
    if "list" in schema.permissions and access.may(user, schema, "export"):
        allowed.append("export")
    if "list" in allowed and schema.has_stats:
        allowed.append("stats")
    if "create" in allowed and schema.importable:
        allowed.append("import")
    if {"create", "update", "delete"} & set(allowed):
        allowed.append("bulk")
    if realtime and access.may(user, schema, "read"):
        allowed.append("realtime")
    return allowed


def _target(access, relation) -> ModelSchema | None:
    return access.schemas.get(relation.target_plural) or next(
        (s for s in access.schemas.values() if relation.target in (s.name, s.plural)), None)


def _fields(access, schema: ModelSchema, user, operations: list[str]) -> list[dict]:
    visible, writable = response_fields(schema), writable_fields(schema)
    role = "admin" if access.auth is None else "public" if user is None else access.auth.get_role(user)
    given = set(access.scope(user, role, schema) or {})  # by the server, whatever the caller sends
    if user is not None and schema.current_user_field:
        given |= {schema.current_user_field, f"{schema.current_user_field}_id"}
    fields = []
    for f in schema.fields:
        if f.name not in visible and f.name not in writable:
            continue
        written = f.name in writable and f.name not in given
        create, update = written and "create" in operations, written and "update" in operations
        field = {
            "name": f.name, **field_schema(f), "read": f.name in visible, "create": create, "update": update,
            "required": create and f.required,
        }
        if f.type == FieldType.TEXT:
            field["multiline"] = True
        if f.constraints.get("zoned"):
            field["zoned"] = True  # its dates carry a time zone
        target = _target(access, f.relation) if f.relation else None
        if target is not None and "list" in target.permissions and access.may(user, target, "list"):
            field["relation"] = {"path": target.plural, "key": target.key}
            if f.relation.target_plural:
                field["relation"]["expand"] = f.name.removesuffix("_id")
        fields.append(field)
    return fields
