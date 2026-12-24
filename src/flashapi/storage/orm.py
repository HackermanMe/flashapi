from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from flashapi.core.listing import beyond_reach
from flashapi.core.schema import FieldType
from flashapi.core.stats import UNITS, label
from flashapi.features.filtering import Untranslatable, typed, typed_scope
from flashapi.storage.base import Storage

SOFT_DELETE_FIELD = "deleted_at"


class DjangoORMStorage(Storage):
    """Storage backend that delegates to Django's ORM."""

    def __init__(self, model_class: type) -> None:
        self._model = model_class
        self._has_deleted_at = self._check_has_field(SOFT_DELETE_FIELD)

    def _check_has_field(self, field_name: str) -> bool:
        try:
            self._model._meta.get_field(field_name)
            return True
        except Exception:
            return False

    def _savepoint(self):
        """With ATOMIC_REQUESTS, a refused write must not spoil the transaction of the request."""
        from django.db import router, transaction

        return transaction.atomic(using=router.db_for_write(self._model))

    def create(self, table: str, data: dict[str, Any]) -> dict[str, Any]:
        with self._savepoint():
            instance = self._model.objects.create(**data)
        return self._to_dict(instance)

    def _get_instance(self, item_id, lookup_field="id"):
        from django.core.exceptions import ValidationError

        try:
            if lookup_field == "id":
                return self._model.objects.get(pk=item_id)
            return self._model.objects.get(**{lookup_field: item_id})
        except self._model.DoesNotExist:
            return None
        except (ValueError, TypeError, OverflowError, ValidationError):
            return None  # this text cannot be the key of any record

    def get(self, table: str, item_id: int | str, *, lookup_field: str = "id") -> dict[str, Any] | None:
        instance = self._get_instance(item_id, lookup_field)
        if instance is None:
            return None
        # Fix Bug #3: Respect soft delete in GET /{id}
        if self._has_deleted_at and getattr(instance, SOFT_DELETE_FIELD, None) is not None:
            return None
        return self._to_dict(instance)

    def list_all(self, table: str, *, include_deleted: bool = False, only_deleted: bool = False) -> list[dict[str, Any]]:
        qs = self._model.objects.all()
        if self._has_deleted_at:
            if only_deleted:
                qs = qs.filter(**{SOFT_DELETE_FIELD + "__isnull": False})
            elif not include_deleted:
                qs = qs.filter(**{SOFT_DELETE_FIELD + "__isnull": True})
        return [self._to_dict(obj) for obj in qs]

    def get_any(self, table: str, item_id: int | str, *, lookup_field: str = "id") -> dict[str, Any] | None:
        instance = self._get_instance(item_id, lookup_field)
        return None if instance is None else self._to_dict(instance)

    def _kind(self, name: str) -> FieldType:
        """The type of a field, when comparing it in SQL means the same as in Python."""
        from django.core.exceptions import FieldDoesNotExist
        from django.db import models

        try:
            field = self._model._meta.get_field(name)
        except FieldDoesNotExist as e:
            raise Untranslatable from e
        if getattr(field, "related_model", None):
            field = field.target_field
        for django_type, field_type in (
            ((models.CharField, models.TextField, models.FileField), FieldType.STRING),
            ((models.IntegerField, models.AutoField), FieldType.INTEGER),
            ((models.FloatField, models.DecimalField), FieldType.FLOAT),
            (models.BooleanField, FieldType.BOOLEAN), (models.DateTimeField, FieldType.DATETIME),
            (models.DateField, FieldType.DATE), (models.TimeField, FieldType.TIME), (models.UUIDField, FieldType.UUID),
        ):
            if isinstance(field, django_type):
                return field_type
        raise Untranslatable

    def _bound(self, value: Any) -> Any:
        from django.conf import settings
        from django.utils import timezone as tz

        if isinstance(value, datetime):
            if settings.USE_TZ and tz.is_naive(value):
                return tz.make_aware(value)
            if not settings.USE_TZ and tz.is_aware(value):
                return tz.make_naive(value)
        return value

    def _text(self, text: str) -> str:
        from django.db import connections

        # the LIKE of SQLite only ignores the case of ASCII letters
        if not text.isascii() and connections[self._model.objects.db].vendor == "sqlite":
            raise Untranslatable
        return text

    def _condition(self, f):
        from django.db.models import Q

        kind = self._kind(f.field)
        if f.op == "isnull":
            return Q(**{f"{f.field}__isnull": f.value.lower() in ("true", "1", "yes")})
        if f.op in ("contains", "startswith", "endswith"):
            if kind != FieldType.STRING:
                raise Untranslatable
            return Q(**{f"{f.field}__i{f.op}": self._text(f.value)})
        if f.op == "in":
            return Q(**{f"{f.field}__in": [self._bound(typed(kind, part.strip())) for part in f.value.split(",")]})
        value = self._bound(typed(kind, f.value))
        if f.op == "neq":
            return ~Q(**{f.field: value}) & Q(**{f"{f.field}__isnull": False})
        return Q(**{f.field if f.op == "eq" else f"{f.field}__{f.op}": value})

    def _matching(self, query):
        """The records of a query, in no order. Raises Untranslatable."""
        from django.db.models import Q

        rows = self._model.objects.all()
        for f in query.filters:
            rows = rows.filter(self._condition(f))
        for name, value in query.scope.items():
            rows = rows.filter(**{name: typed_scope(self._kind(name), value)})
        if query.search:
            found = Q(pk__in=[])
            for name in query.search_fields:
                if self._kind(name) == FieldType.STRING:
                    found |= Q(**{f"{name}__icontains": self._text(query.search)})
            rows = rows.filter(found)
        if self._has_deleted_at:
            rows = rows.filter(**{f"{SOFT_DELETE_FIELD}__isnull": not query.only_deleted})
        return rows

    def query(self, table: str, query) -> tuple[list[dict[str, Any]], int] | None:
        from django.db.models import F

        try:
            rows = self._matching(query)
            order = ["pk"]
            if query.sort:
                name, descending = query.sort
                self._kind(name)
                # a missing value comes last, whatever the database prefers
                order = [F(name).desc(nulls_last=True) if descending else F(name).asc(nulls_last=True), "pk"]
        except Untranslatable:
            return None

        total = rows.count()
        if beyond_reach(query):
            return [], total
        rows = rows.order_by(*order)
        if query.limit is not None:
            rows = rows[query.offset:query.offset + query.limit]
        return [self._to_dict(obj) for obj in rows], total

    def stats(self, table: str, plan) -> list[tuple] | None:
        from django.db.models import Avg, Count, F, Max, Min, Sum
        from django.db.models.functions import Extract

        try:
            rows = self._matching(plan.query).order_by()
        except Untranslatable:
            return None
        functions = {"sum": Sum, "avg": Avg, "min": Min, "max": Max}
        # names of ours: the ones of the model are taken
        figures = {"flash_count": Count("pk"), **{
            f"flash_{i}": functions[f](name) for i, (f, name) in enumerate(plan.metrics)
        }}
        if not plan.group:
            found = rows.aggregate(**figures)
            return [(None, *(found[name] for name in figures))]
        if plan.unit:
            units = list(UNITS)[:list(UNITS).index(plan.unit) + 1]
            groups = {f"flash_{unit}": Extract(plan.group, unit) for unit in units}
        else:
            groups = {"flash_group": F(plan.group)}
        keys = list(groups) if plan.order == 0 else [list(figures)[plan.order - 1]]
        order = [F(k).desc(nulls_last=True) if plan.descending else F(k).asc(nulls_last=True) for k in keys]
        order += [F(name).asc(nulls_last=True) for name in groups if name not in keys]
        rows = rows.annotate(**groups).values(*groups).annotate(**figures).order_by(*order)[:plan.limit + 1]
        return [(
            label([row[name] for name in groups]) if plan.unit else self._serialize_value(row["flash_group"]),
            *(row[name] for name in figures),
        ) for row in rows]

    def update(self, table: str, item_id: int | str, data: dict[str, Any], *, lookup_field: str = "id") -> dict[str, Any] | None:
        instance = self._get_instance(item_id, lookup_field)
        if instance is None:
            return None

        for key, value in data.items():
            setattr(instance, key, value)
        with self._savepoint():
            instance.save()
        return self._to_dict(instance)

    def delete(self, table: str, item_id: int | str, *, soft: bool = True, lookup_field: str = "id") -> bool:
        instance = self._get_instance(item_id, lookup_field)
        if instance is None:
            return False
        if soft and self._has_deleted_at:
            if getattr(instance, SOFT_DELETE_FIELD, None) is not None:
                return False
            setattr(instance, SOFT_DELETE_FIELD, datetime.now(timezone.utc))
            instance.save()
        else:
            with self._savepoint():
                instance.delete()
        return True

    def restore(self, table: str, item_id: int | str, *, lookup_field: str = "id") -> bool:
        if not self._has_deleted_at:
            return False
        instance = self._get_instance(item_id, lookup_field)
        if instance is None:
            return False
        if getattr(instance, SOFT_DELETE_FIELD, None) is None:
            return False
        setattr(instance, SOFT_DELETE_FIELD, None)
        instance.save()
        return True

    def _to_dict(self, instance) -> dict[str, Any]:

        data = {}
        for field in instance._meta.get_fields():
            if field.many_to_many or field.one_to_many:
                continue
            if hasattr(field, "related_model") and field.related_model:
                name = field.attname
            else:
                name = field.name
            value = getattr(instance, name, None)
            data[name] = self._serialize_value(value)
        return data

    def _serialize_value(self, value) -> Any:
        from datetime import date, datetime, time
        from decimal import Decimal

        if value is None:
            return None
        if isinstance(value, (str, int, float, bool)):
            return value
        if isinstance(value, Decimal):
            return float(value)
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, time):
            return value.isoformat()
        if isinstance(value, (dict, list)):
            return value  # a JSON or an array field
        if hasattr(value, "field") and hasattr(value, "name"):
            try:
                return value.name or None
            except (ValueError, AttributeError):
                return None
        return str(value)
