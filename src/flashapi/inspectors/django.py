from __future__ import annotations

from django.conf import settings

from flashapi.core.pluralize import pluralize
from flashapi.core.schema import FieldSchema, FieldType, ModelSchema, RelationSchema
from flashapi.inspectors.base import Inspector

DJANGO_TYPE_MAP = {
    "AutoField": FieldType.INTEGER,
    "BigAutoField": FieldType.INTEGER,
    "SmallAutoField": FieldType.INTEGER,
    "CharField": FieldType.STRING,
    "TextField": FieldType.TEXT,
    "IntegerField": FieldType.INTEGER,
    "BigIntegerField": FieldType.INTEGER,
    "SmallIntegerField": FieldType.INTEGER,
    "PositiveIntegerField": FieldType.INTEGER,
    "FloatField": FieldType.FLOAT,
    "DecimalField": FieldType.FLOAT,
    "BooleanField": FieldType.BOOLEAN,
    "DateField": FieldType.DATE,
    "DateTimeField": FieldType.DATETIME,
    "TimeField": FieldType.TIME,
    "UUIDField": FieldType.UUID,
    "JSONField": FieldType.JSON,
    "BinaryField": FieldType.BINARY,
    "EmailField": FieldType.STRING,
    "URLField": FieldType.STRING,
    "SlugField": FieldType.STRING,
    "FileField": FieldType.STRING,
    "ImageField": FieldType.STRING,
}


class DjangoInspector(Inspector):
    def inspect(self, model_class: type, plural: str | None = None) -> ModelSchema:
        from django.db.models.fields import NOT_PROVIDED

        meta = model_class._meta
        fields: list[FieldSchema] = []

        for f in meta.get_fields():
            if f.many_to_many or f.one_to_many:
                continue

            field_type_name = type(f).__name__
            field_type = DJANGO_TYPE_MAP.get(field_type_name, FieldType.STRING)

            constraints = {"zoned": True} if f.get_internal_type() == "DateTimeField" and settings.USE_TZ else {}
            if hasattr(f, "max_length") and f.max_length:
                constraints["max_length"] = f.max_length
            if getattr(f, "choices", None):
                values = [value for value, _ in f.flatchoices if value is not None]
                constraints = {"enum": [*values, ""] if getattr(f, "blank", False) and "" not in values else values}

            relation = None
            is_fk = hasattr(f, "related_model") and f.related_model
            if is_fk:
                relation = RelationSchema(
                    type="one_to_one" if f.one_to_one else "many_to_one",
                    target=f.related_model.__name__,
                )
                target_pk = f.related_model._meta.pk
                target_type_name = type(target_pk).__name__
                field_type = DJANGO_TYPE_MAP.get(target_type_name, FieldType.INTEGER)

            is_pk = getattr(f, "primary_key", False)
            auto_generated = field_type_name in ("AutoField", "BigAutoField", "SmallAutoField")
            raw_default = getattr(f, "default", NOT_PROVIDED)
            has_real_default = raw_default is not NOT_PROVIDED and raw_default is not None
            has_callable_default = has_real_default and callable(raw_default)
            auto_now_add = getattr(f, "auto_now_add", False)
            auto_now = getattr(f, "auto_now", False)
            if is_pk and has_real_default and not auto_generated:
                auto_generated = True
            if has_callable_default or auto_now_add or auto_now:
                auto_generated = True
            required = not getattr(f, "blank", False) and not getattr(f, "null", False) and not has_real_default
            default = raw_default if has_real_default else None

            field_name = getattr(f, "attname", f.name) if is_fk else f.name

            fields.append(FieldSchema(
                name=field_name,
                type=field_type,
                required=required and not is_pk,
                default=default,
                constraints=constraints,
                primary_key=is_pk,
                auto_generated=auto_generated,
                relation=relation,
            ))

        model_name = model_class.__name__
        plural_name = plural or pluralize(model_name)

        return ModelSchema(name=model_name, plural=plural_name, fields=fields)
