from __future__ import annotations

from dataclasses import MISSING
from dataclasses import fields as dc_fields
from enum import Enum
from typing import get_type_hints

from flashapi.core.constraints import choices
from flashapi.core.pluralize import pluralize
from flashapi.core.schema import FieldSchema, FieldType, ModelSchema
from flashapi.inspectors.base import Inspector
from flashapi.inspectors.pydantic import resolve_type


class DataclassInspector(Inspector):
    def _extract_visibility(self, f) -> dict:
        visibility = {}
        meta = f.metadata or {}
        for key in ("readonly", "writeonly", "hidden", "export_exclude"):
            if meta.get(key):
                visibility[key] = True
        return visibility

    def inspect(self, model_class: type, plural: str | None = None) -> ModelSchema:
        schema_fields: list[FieldSchema] = []
        schema_fields.append(
            FieldSchema(name="id", type=FieldType.INTEGER, required=False, primary_key=True, auto_generated=True),
        )

        try:
            hints = get_type_hints(model_class)  # "int" under `from __future__ import annotations`
        except NameError:
            hints = {}  # a type only known while type checking
        for f in dc_fields(model_class):
            hint = hints.get(f.name, f.type)
            field_type = resolve_type(hint)
            values = choices(hint)
            required = f.default is MISSING and f.default_factory is MISSING
            default = None if required else f.default
            if isinstance(default, Enum):
                default = default.value
            visibility = self._extract_visibility(f)

            schema_fields.append(FieldSchema(
                name=f.name,
                type=field_type,
                required=required,
                default=default,
                constraints={"enum": values} if values else {},
                **visibility,
            ))

        model_name = model_class.__name__
        plural_name = plural or pluralize(model_name)

        return ModelSchema(name=model_name, plural=plural_name, fields=schema_fields)
