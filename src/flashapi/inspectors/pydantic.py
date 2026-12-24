from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
from enum import Enum
from types import UnionType
from typing import Annotated, Any, Union, get_args, get_origin
from uuid import UUID

from flashapi.core.constraints import choices
from flashapi.core.pluralize import pluralize
from flashapi.core.schema import FieldSchema, FieldType, ModelSchema
from flashapi.inspectors.base import Inspector

TYPE_MAP: dict[type, FieldType] = {
    str: FieldType.STRING,
    int: FieldType.INTEGER,
    float: FieldType.FLOAT,
    bool: FieldType.BOOLEAN,
    datetime: FieldType.DATETIME,
    date: FieldType.DATE,
    time: FieldType.TIME,
    UUID: FieldType.UUID,
    Decimal: FieldType.FLOAT,
    bytes: FieldType.BINARY,
    dict: FieldType.JSON,
    list: FieldType.JSON,
}


def resolve_type(annotation: Any) -> FieldType:
    origin = get_origin(annotation)
    if origin is Annotated:
        return resolve_type(get_args(annotation)[0])
    if origin in (Union, UnionType):
        options = [a for a in get_args(annotation) if a is not type(None)]
        return resolve_type(options[0])
    values = choices(annotation)
    if values:
        return TYPE_MAP.get(type(values[0]), FieldType.STRING)
    return TYPE_MAP.get(origin or annotation, FieldType.STRING)


class PydanticInspector(Inspector):
    def inspect(self, model_class: type, plural: str | None = None) -> ModelSchema:
        from pydantic import BaseModel

        if not issubclass(model_class, BaseModel):
            msg = f"{model_class} is not a Pydantic model"
            raise TypeError(msg)

        fields: list[FieldSchema] = []
        fields.append(FieldSchema(name="id", type=FieldType.INTEGER, required=False, primary_key=True, auto_generated=True))

        for name, field_info in model_class.model_fields.items():
            field_type = resolve_type(field_info.annotation)
            constraints = self._extract_constraints(field_info)
            required = field_info.is_required()
            default = field_info.default if not required else None
            if isinstance(default, Enum):
                default = default.value
            visibility = self._extract_visibility(field_info)

            fields.append(FieldSchema(
                name=name,
                type=field_type,
                required=required,
                default=default,
                constraints=constraints,
                **visibility,
            ))

        model_name = model_class.__name__
        plural_name = plural or pluralize(model_name)

        return ModelSchema(name=model_name, plural=plural_name, fields=fields)

    def _extract_constraints(self, field_info: Any) -> dict:
        constraints = {}
        metadata = getattr(field_info, "metadata", [])
        for m in metadata:
            if hasattr(m, "max_length"):
                constraints["max_length"] = m.max_length
            if hasattr(m, "min_length"):
                constraints["min_length"] = m.min_length
            if hasattr(m, "ge"):
                constraints["min_value"] = m.ge
            if hasattr(m, "le"):
                constraints["max_value"] = m.le
            if hasattr(m, "gt"):
                constraints["above"] = m.gt
            if hasattr(m, "lt"):
                constraints["below"] = m.lt
            if getattr(m, "pattern", None):
                constraints["pattern"] = getattr(m.pattern, "pattern", m.pattern)
        values = choices(field_info.annotation)
        if values:
            constraints["enum"] = values
        return constraints

    def _extract_visibility(self, field_info: Any) -> dict:
        visibility = {}
        extra = getattr(field_info, "json_schema_extra", None) or {}
        flash = extra.get("flash", {}) if isinstance(extra, dict) else {}
        for key in ("readonly", "writeonly", "hidden", "export_exclude"):
            if flash.get(key):
                visibility[key] = True
        if flash.get("auto"):
            visibility["auto"] = flash["auto"]
            visibility["auto_generated"] = True
        return visibility
