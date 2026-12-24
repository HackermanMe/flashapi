"""OpenAPI schema generation and Swagger UI for Flask and Django."""

from typing import Any

from flashapi.core import stats
from flashapi.core.listing import available_fields
from flashapi.core.schema import FieldSchema, FieldType, ModelSchema
from flashapi.core.visibility import response_fields, writable_fields

FIELD_TYPE_TO_OPENAPI = {
    FieldType.STRING: {"type": "string"},
    FieldType.INTEGER: {"type": "integer"},
    FieldType.FLOAT: {"type": "number"},
    FieldType.BOOLEAN: {"type": "boolean"},
    FieldType.DATE: {"type": "string", "format": "date"},
    FieldType.DATETIME: {"type": "string", "format": "date-time"},
    FieldType.TIME: {"type": "string", "format": "time"},
    FieldType.UUID: {"type": "string", "format": "uuid"},
    FieldType.JSON: {"type": ["object", "array"]},
    FieldType.TEXT: {"type": "string"},
    FieldType.BINARY: {"type": "string", "format": "binary"},
}

SWAGGER_UI_HTML = """<!DOCTYPE html>
<html>
<head>
    <title>{title} - Docs</title>
    <meta charset="utf-8"/>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <link rel="stylesheet" type="text/css" href="https://unpkg.com/swagger-ui-dist@5/swagger-ui.css">
</head>
<body>
    <div id="swagger-ui"></div>
    <script src="https://unpkg.com/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
    <script>
    SwaggerUIBundle({{
        url: "{openapi_url}",
        dom_id: '#swagger-ui',
        presets: [
            SwaggerUIBundle.presets.apis,
            SwaggerUIBundle.SwaggerUIStandalonePreset
        ],
        layout: "BaseLayout"
    }})
    </script>
</body>
</html>"""


def generate_openapi_schema(
    schemas: list[ModelSchema],
    title: str = "FlashAPI",
    version: str = "0.1.0",
    description: str = "Define your models. FlashAPI does the rest.",
    trailing_slash: bool = False,
) -> dict[str, Any]:
    """Generate a full OpenAPI 3.1.0 schema from model schemas."""
    paths = {}
    components_schemas = {}

    for schema in schemas:
        components_schemas[schema.name] = _build_model_schema(schema)
        components_schemas[f"{schema.name}Create"] = _build_input_schema(schema)
        model_paths = _build_paths(schema, trailing_slash=trailing_slash)
        paths.update(model_paths)

    return {
        "openapi": "3.1.0",
        "info": {
            "title": title,
            "version": version,
            "description": description,
        },
        "paths": paths,
        "components": {
            "schemas": components_schemas,
        },
        "x-flashapi": describe(schemas),
    }


_FIGURES = {"type": "object", "additionalProperties": {"type": ["number", "null"]}}
STATS_SCHEMA = {
    "type": "object", "required": ["data", "meta"], "properties": {
        "data": {"type": "array", "items": {
            "type": "object", "required": ["count"], "properties": {
                "group": {"type": ["string", "number", "boolean", "null"]},
                "count": {"type": "integer"}, **dict.fromkeys(stats.FUNCTIONS, _FIGURES),
            },
        }},
        "meta": {"type": "object", "required": ["total", "truncated"], "properties": {
            "total": {"type": "integer"}, "truncated": {"type": "boolean"},
        }},
    },
}


def field_schema(field: FieldSchema) -> dict:
    prop = dict(FIELD_TYPE_TO_OPENAPI.get(field.type, {"type": "string"}))
    for limit, name in (
        ("max_length", "maxLength"), ("min_length", "minLength"), ("min_value", "minimum"), ("max_value", "maximum"),
        ("above", "exclusiveMinimum"), ("below", "exclusiveMaximum"), ("pattern", "pattern"), ("enum", "enum"),
    ):
        if field.constraints.get(limit) is not None:
            prop[name] = field.constraints[limit]
    return prop


def _build_model_schema(schema: ModelSchema) -> dict:
    """What a read returns: the visible fields, all present, null when empty."""
    visible = response_fields(schema)
    properties = {}
    for field in schema.fields:
        if field.name not in visible:
            continue
        prop = properties[field.name] = field_schema(field)
        if not field.required and not field.primary_key:
            kinds = prop["type"] if isinstance(prop["type"], list) else [prop["type"]]
            prop["type"] = [*kinds, "null"]
            if "enum" in prop:
                prop["enum"] = [*prop["enum"], None]
    return {"type": "object", "properties": properties, "required": list(properties)}


def _build_input_schema(schema: ModelSchema) -> dict:
    """What a create accepts."""
    writable = writable_fields(schema)
    fields = [f for f in schema.fields if f.name in writable]
    result = {"type": "object", "properties": {f.name: field_schema(f) for f in fields}}
    if any(f.required for f in fields):
        result["required"] = [f.name for f in fields if f.required]
    return result


def describe(schemas: list[ModelSchema]) -> dict:
    """The models behind the paths, for tools that generate code (flashapi-types)."""
    return {"entities": {
        s.plural: {
            "schema": s.name, "create": f"{s.name}Create", "key": s.lookup_field, "operations": s.permissions,
            "filters": sorted(available_fields(s)),
        }
        for s in schemas
    }}


def _resolve_lookup_type(schema: ModelSchema) -> dict:
    """Get the OpenAPI type for the lookup field (item_id parameter)."""
    lf = schema.lookup_field or "id"
    for field in schema.fields:
        if field.name == lf or (field.primary_key and lf == "id"):
            return dict(FIELD_TYPE_TO_OPENAPI.get(field.type, {"type": "string"}))
    return {"type": "string"}


def _build_paths(schema: ModelSchema, trailing_slash: bool = False) -> dict:
    paths = {}
    table = schema.plural
    tag = schema.name
    suffix = "/" if trailing_slash else ""
    lookup_schema = _resolve_lookup_type(schema)

    collection_ops = {}
    detail_ops = {}

    if "list" in schema.permissions:
        collection_ops["get"] = {
            "tags": [tag],
            "summary": f"List all {table}",
            "parameters": [
                {"name": "page", "in": "query", "schema": {"type": "integer", "default": 0}},
                {"name": "size", "in": "query", "schema": {"type": "integer", "default": 20}},
                {"name": "sort", "in": "query", "schema": {"type": "string"}},
                {"name": "search", "in": "query", "schema": {"type": "string"}},
                {"name": "deleted", "in": "query", "schema": {"type": "boolean", "default": False}},
                {"name": "expand", "in": "query", "schema": {"type": "string"}},
            ],
            "responses": {
                "200": {
                    "description": "Paginated list",
                    "content": {"application/json": {"schema": {
                        "type": "object",
                        "properties": {
                            "data": {"type": "array", "items": {"$ref": f"#/components/schemas/{schema.name}"}},
                            "meta": {"type": "object"},
                        },
                    }}},
                },
            },
        }

    if "create" in schema.permissions:
        collection_ops["post"] = {
            "tags": [tag],
            "summary": f"Create a {schema.name.lower()}",
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": {"$ref": f"#/components/schemas/{schema.name}Create"}}},
            },
            "responses": {
                "201": {
                    "description": "Created",
                    "content": {"application/json": {"schema": {
                        "type": "object",
                        "properties": {"data": {"$ref": f"#/components/schemas/{schema.name}"}},
                    }}},
                },
            },
        }

    if "read" in schema.permissions:
        detail_ops["get"] = {
            "tags": [tag],
            "summary": f"Get a {schema.name.lower()} by ID",
            "parameters": [
                {"name": "item_id", "in": "path", "required": True, "schema": lookup_schema},
                {"name": "expand", "in": "query", "schema": {"type": "string"}},
            ],
            "responses": {
                "200": {
                    "description": "Item detail",
                    "content": {"application/json": {"schema": {
                        "type": "object",
                        "properties": {"data": {"$ref": f"#/components/schemas/{schema.name}"}},
                    }}},
                },
                "404": {"description": "Not found"},
            },
        }

    if "update" in schema.permissions:
        detail_ops["put"] = {
            "tags": [tag],
            "summary": f"Update a {schema.name.lower()}",
            "parameters": [
                {"name": "item_id", "in": "path", "required": True, "schema": lookup_schema},
            ],
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": {"$ref": f"#/components/schemas/{schema.name}Create"}}},
            },
            "responses": {
                "200": {
                    "description": "Updated",
                    "content": {"application/json": {"schema": {
                        "type": "object",
                        "properties": {"data": {"$ref": f"#/components/schemas/{schema.name}"}},
                    }}},
                },
                "404": {"description": "Not found"},
            },
        }

    if "delete" in schema.permissions:
        detail_ops["delete"] = {
            "tags": [tag],
            "summary": f"{'Soft delete' if schema.soft_delete else 'Delete'} a {schema.name.lower()}",
            "parameters": [
                {"name": "item_id", "in": "path", "required": True, "schema": lookup_schema},
            ],
            "responses": {
                "204": {"description": "Deleted"},
                "404": {"description": "Not found"},
            },
        }

    if collection_ops:
        paths[f"/{table}{suffix}"] = collection_ops
    if detail_ops:
        paths[f"/{table}/{{item_id}}{suffix}"] = detail_ops

    if "delete" in schema.permissions and schema.soft_delete:
        paths[f"/{table}/{{item_id}}/restore{suffix}"] = {
            "post": {
                "tags": [tag],
                "summary": f"Restore soft-deleted {schema.name.lower()}",
                "parameters": [
                    {"name": "item_id", "in": "path", "required": True, "schema": lookup_schema},
                ],
                "responses": {
                    "204": {"description": "Restored"},
                    "404": {"description": "Not found"},
                },
            },
        }

    if "create" in schema.permissions:
        paths[f"/{table}/bulk{suffix}"] = {
            "post": {
                "tags": [tag],
                "summary": f"Bulk create {table}",
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": {
                        "type": "array",
                        "items": {"$ref": f"#/components/schemas/{schema.name}Create"},
                    }}},
                },
                "responses": {
                    "201": {
                        "description": "Bulk created",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                },
            },
        }

    if "list" in schema.permissions:
        paths[f"/{table}/export{suffix}"] = {
            "get": {
                "tags": [tag],
                "summary": f"Export {table}",
                "parameters": [
                    {"name": "format", "in": "query",
                     "schema": {"type": "string", "enum": ["csv", "xlsx", "pdf"], "default": "csv"}},
                    {"name": "fields", "in": "query", "schema": {"type": "string"},
                     "description": "Columns to export, comma-separated, in that order"},
                    {"name": "search", "in": "query", "schema": {"type": "string"},
                     "description": "Same as in the list, like the filters and the sort"},
                    {"name": "sort", "in": "query", "schema": {"type": "string"}, "description": "field,asc or field,desc"},
                ],
                "responses": {
                    "200": {"description": "Export file"},
                },
            },
        }

    if schema.has_stats:
        def param(name, description, **kind):
            return {"name": name, "in": "query", "schema": kind or {"type": "string"}, "description": description}

        paths[f"/{table}/stats{suffix}"] = {
            "get": {
                "tags": [tag],
                "summary": f"Figures about {table}: how many, sums, averages, per group",
                "parameters": [
                    param("groupBy", "One of " + ", ".join(stats.groupable(schema))
                          + ". A date is cut with :day, :month or :year"),
                    param("metrics", "Comma-separated sum:field, avg:field, min:field, max:field. Fields: "
                          + (", ".join(stats.measurable(schema)) or "none")),
                    param("sort", "count, group or one of the metrics, then ,asc or ,desc"),
                    param("size", "The most groups to give", type="integer", minimum=1, maximum=stats.MAX_GROUPS,
                          default=stats.DEFAULT_GROUPS),
                    param("search", "Same as in the list, like the filters"),
                ],
                "responses": {"200": {
                    "description": "One row per group",
                    "content": {"application/json": {"schema": STATS_SCHEMA}},
                }},
            },
        }

    if "read" in schema.permissions and schema.audit:
        paths[f"/{table}/{{item_id}}/history{suffix}"] = {
            "get": {
                "tags": [tag],
                "summary": f"Audit history for {schema.name.lower()}",
                "parameters": [
                    {"name": "item_id", "in": "path", "required": True, "schema": lookup_schema},
                ],
                "responses": {
                    "200": {"description": "Audit history"},
                },
            },
        }

    return paths



def get_swagger_html(title: str = "FlashAPI", openapi_url: str = "/openapi.json") -> str:
    return SWAGGER_UI_HTML.format(title=title, openapi_url=openapi_url)
