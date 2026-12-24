from __future__ import annotations

from flashapi.core.pluralize import pluralize
from flashapi.core.schema import FieldSchema, FieldType, ModelSchema, RelationSchema
from flashapi.inspectors.base import Inspector


def _map_sa_type(col_type) -> FieldType:
    type_name = type(col_type).__name__.upper()
    mapping = {
        "VARCHAR": FieldType.STRING,
        "STRING": FieldType.STRING,
        "TEXT": FieldType.TEXT,
        "INTEGER": FieldType.INTEGER,
        "BIGINTEGER": FieldType.INTEGER,
        "SMALLINTEGER": FieldType.INTEGER,
        "FLOAT": FieldType.FLOAT,
        "NUMERIC": FieldType.FLOAT,
        "BOOLEAN": FieldType.BOOLEAN,
        "DATE": FieldType.DATE,
        "DATETIME": FieldType.DATETIME,
        "TIME": FieldType.TIME,
        "UUID": FieldType.UUID,
        "JSON": FieldType.JSON,
        "BLOB": FieldType.BINARY,
        "LARGEBINARY": FieldType.BINARY,
    }
    return mapping.get(type_name, FieldType.STRING)


class SQLAlchemyInspector(Inspector):
    def inspect(self, model_class: type, plural: str | None = None) -> ModelSchema:
        table = model_class.__table__
        fields: list[FieldSchema] = []

        for col in table.columns:
            field_type = _map_sa_type(col.type)
            constraints = {"zoned": True} if getattr(col.type, "timezone", False) else {}

            if hasattr(col.type, "length") and col.type.length:
                constraints["max_length"] = col.type.length
            if getattr(col.type, "enums", None):
                members = col.type.enum_class
                constraints = {"enum": [m.value for m in members] if members else list(col.type.enums)}
                if members:
                    constraints["enum_names"] = list(col.type.enums)  # how the database keeps them

            relation = None
            if col.foreign_keys:
                fk = next(iter(col.foreign_keys))
                target_table = fk.column.table.name
                relation = RelationSchema(type="many_to_one", target=target_table)

            has_default = col.default is not None or col.server_default is not None
            has_callable_default = col.default is not None and callable(getattr(col.default, "arg", None))
            is_auto_int = (
                col.primary_key
                and col.autoincrement is not False
                and field_type == FieldType.INTEGER
            )
            auto_generated = is_auto_int or (col.primary_key and has_default) or has_callable_default

            default_value = None
            if col.default and not callable(getattr(col.default, "arg", None)):
                default_value = col.default.arg

            visibility = {}
            info = getattr(col, "info", {}) or {}
            for key in ("readonly", "writeonly", "hidden", "export_exclude"):
                if info.get(key):
                    visibility[key] = True

            fields.append(FieldSchema(
                name=col.name,
                type=field_type,
                required=not col.nullable and not col.primary_key and not has_default,
                default=default_value,
                constraints=constraints,
                primary_key=col.primary_key,
                auto_generated=auto_generated,
                relation=relation,
                **visibility,
            ))

        model_name = model_class.__name__
        plural_name = plural or pluralize(model_name)

        return ModelSchema(name=model_name, plural=plural_name, fields=fields)
