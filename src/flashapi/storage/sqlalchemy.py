from __future__ import annotations

from datetime import date, datetime, time, timezone
from enum import Enum
from typing import Any

from flashapi.core.listing import beyond_reach
from flashapi.core.schema import FieldType
from flashapi.core.stats import UNITS, label
from flashapi.features.filtering import Untranslatable, typed, typed_scope
from flashapi.storage.base import Storage

SOFT_DELETE_FIELD = "deleted_at"


class SQLAlchemyStorage(Storage):
    """Storage backend that delegates to a SQLAlchemy session."""

    def __init__(self, session_factory, model_class: type) -> None:
        self._session_factory = session_factory
        self._model = model_class
        self._column_types = {
            col.name: col.type for col in model_class.__table__.columns
        }
        self._has_deleted_at = SOFT_DELETE_FIELD in self._column_types

    def _coerce_values(self, data: dict[str, Any]) -> dict[str, Any]:
        """Convert string values to proper Python types based on column definitions."""
        from sqlalchemy import Boolean, Date, DateTime, Time
        from sqlalchemy import Enum as EnumColumn

        coerced = {}
        for key, value in data.items():
            if value is None:
                coerced[key] = None
                continue

            col_type = self._column_types.get(key)
            if col_type is None:
                coerced[key] = value
                continue

            if isinstance(col_type, EnumColumn) and col_type.enum_class and not isinstance(value, Enum):
                # by value, as it is read; a name goes through as well
                coerced[key] = next((m for m in col_type.enum_class if m.value == value), value)
            elif isinstance(col_type, DateTime) and isinstance(value, str):
                coerced[key] = datetime.fromisoformat(value)
            elif isinstance(col_type, Date) and isinstance(value, str):
                coerced[key] = date.fromisoformat(value)
            elif isinstance(col_type, Time) and isinstance(value, str):
                coerced[key] = time.fromisoformat(value)
            elif isinstance(col_type, Boolean) and not isinstance(value, bool):
                coerced[key] = bool(value)
            else:
                coerced[key] = value

        return coerced

    def create(self, table: str, data: dict[str, Any]) -> dict[str, Any]:
        session = self._session_factory()
        try:
            instance = self._model(**self._coerce_values(data))
            session.add(instance)
            session.commit()
            session.refresh(instance)
            return self._to_dict(instance)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _get_by_lookup(self, session, item_id, lookup_field="id"):
        if lookup_field == "id":
            key = next(iter(self._model.__table__.primary_key.columns), None)
            try:
                kind = self._kind(key.name)
            except (Untranslatable, AttributeError):
                kind = None  # a type of your own: the value goes as it is
            if kind in (FieldType.INTEGER, FieldType.UUID, FieldType.STRING):
                try:
                    item_id = self._bound(key.name, typed(kind, str(item_id)))
                except Untranslatable:
                    return None  # this cannot be the key of any record
            return session.get(self._model, item_id)
        col = getattr(self._model, lookup_field, None)
        if col is None:
            return None
        return session.query(self._model).filter(col == item_id).first()

    def get(self, table: str, item_id: int | str, *, lookup_field: str = "id") -> dict[str, Any] | None:
        session = self._session_factory()
        try:
            instance = self._get_by_lookup(session, item_id, lookup_field)
            if instance is None or self._is_deleted(instance):
                return None
            return self._to_dict(instance)
        finally:
            session.close()

    def list_all(self, table: str, *, include_deleted: bool = False, only_deleted: bool = False) -> list[dict[str, Any]]:
        session = self._session_factory()
        try:
            query = session.query(self._model)
            if self._has_deleted_at:
                col = getattr(self._model, SOFT_DELETE_FIELD)
                if only_deleted:
                    query = query.filter(col.isnot(None))
                elif not include_deleted:
                    query = query.filter(col.is_(None))
            instances = query.all()
            return [self._to_dict(obj) for obj in instances]
        finally:
            session.close()

    def get_any(self, table: str, item_id: int | str, *, lookup_field: str = "id") -> dict[str, Any] | None:
        session = self._session_factory()
        try:
            instance = self._get_by_lookup(session, item_id, lookup_field)
            return None if instance is None else self._to_dict(instance)
        finally:
            session.close()

    def _kind(self, name: str) -> FieldType:
        """The type of a column, when comparing it in SQL means the same as in Python."""
        import sqlalchemy as sa

        kind = self._column_types.get(name)
        if kind is None or isinstance(kind, sa.Enum):
            raise Untranslatable
        for sa_type, field_type in (
            (sa.String, FieldType.STRING), (sa.Integer, FieldType.INTEGER), (sa.Numeric, FieldType.FLOAT),
            (sa.Boolean, FieldType.BOOLEAN), (sa.DateTime, FieldType.DATETIME), (sa.Date, FieldType.DATE),
            (sa.Time, FieldType.TIME), (sa.Uuid, FieldType.UUID),
        ):
            if isinstance(kind, sa_type):
                return field_type
        raise Untranslatable

    def _bound(self, name: str, value: Any) -> Any:
        """A typed value in the form its column wants."""
        kind = self._column_types[name]
        if isinstance(value, datetime) and value.tzinfo and not kind.timezone:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        if self._kind(name) == FieldType.UUID and not kind.as_uuid:
            return str(value)
        return value

    def _condition(self, f):
        import operator

        from sqlalchemy import func

        column, kind = self._model.__table__.c[f.field], self._kind(f.field)
        if f.op == "isnull":
            return column.is_(None) if f.value.lower() in ("true", "1", "yes") else column.isnot(None)
        if f.op in ("contains", "startswith", "endswith"):
            if kind != FieldType.STRING:
                raise Untranslatable
            return getattr(func.lower(column), f.op)(self._lowered(f.value), autoescape=True)
        if f.op == "in":
            return column.in_([self._bound(f.field, typed(kind, part.strip())) for part in f.value.split(",")])
        compare = {"eq": operator.eq, "neq": operator.ne, "gt": operator.gt, "gte": operator.ge,
                   "lt": operator.lt, "lte": operator.le}[f.op]
        return compare(column, self._bound(f.field, typed(kind, f.value)))

    def _lowered(self, text: str) -> str:
        # the lower() of SQLite only knows ASCII letters
        if not text.isascii() and self._session_factory.kw["bind"].dialect.name == "sqlite":
            raise Untranslatable
        return text.lower()

    def _conditions(self, query) -> list:
        """What a record must be to match. Raises Untranslatable or KeyError."""
        from sqlalchemy import func, or_

        columns = self._model.__table__.c
        conditions = [self._condition(f) for f in query.filters]
        for name, value in query.scope.items():
            conditions.append(columns[name] == self._bound(name, typed_scope(self._kind(name), value)))
        if query.search:
            text = self._lowered(query.search)
            conditions.append(or_(False, *(
                func.lower(columns[name]).contains(text, autoescape=True)
                for name in query.search_fields if self._kind(name) == FieldType.STRING
            )))
        if self._has_deleted_at:
            deleted = columns[SOFT_DELETE_FIELD]
            conditions.append(deleted.isnot(None) if query.only_deleted else deleted.is_(None))
        return conditions

    def query(self, table: str, query) -> tuple[list[dict[str, Any]], int] | None:
        from sqlalchemy import func, select

        columns = self._model.__table__.c
        try:
            conditions = self._conditions(query)
            order = list(self._model.__table__.primary_key.columns)
            if query.sort:
                name, descending = query.sort
                self._kind(name)
                column = columns[name]
                # a missing value comes last, whatever the database prefers
                order = [column.is_(None), column.desc() if descending else column.asc(), *order]
        except (Untranslatable, KeyError):
            return None

        session = self._session_factory()
        try:
            total = session.scalar(select(func.count()).select_from(self._model).where(*conditions))
            if beyond_reach(query):
                return [], total
            rows = select(self._model).where(*conditions).order_by(*order)
            if query.limit is not None:
                rows = rows.offset(query.offset).limit(query.limit)
            return [self._to_dict(obj) for obj in session.scalars(rows)], total
        finally:
            session.close()

    def stats(self, table: str, plan) -> list[tuple] | None:
        from sqlalchemy import extract, func, select

        columns = self._model.__table__.c
        try:
            conditions = self._conditions(plan.query)
            groups = [columns[plan.group]] if plan.group else []
            figures = [func.count(), *(getattr(func, f)(columns[name]) for f, name in plan.metrics)]
        except (Untranslatable, KeyError):
            return None
        if plan.unit:
            # the day of a date with a time zone is the one of the database session
            units = list(UNITS)[:list(UNITS).index(plan.unit) + 1]
            groups = [extract(unit, groups[0]) for unit in units]
        rows = select(*groups, *figures).select_from(self._model).where(*conditions)
        if groups:
            keys = groups if plan.order == 0 else [figures[plan.order - 1]]
            order = [keys[0].is_(None), *(key.desc() if plan.descending else key.asc() for key in keys)]
            if plan.order:
                order += [groups[0].is_(None), *groups]
            rows = rows.group_by(*groups).order_by(*order).limit(plan.limit + 1)
        session = self._session_factory()
        try:
            found = [tuple(row) for row in session.execute(rows)]
        finally:
            session.close()
        size = len(groups)
        return [(
            label(row[:size]) if plan.unit else self._serialize_value(row[0]) if groups else None, *row[size:],
        ) for row in found]

    def update(self, table: str, item_id: int | str, data: dict[str, Any], *, lookup_field: str = "id") -> dict[str, Any] | None:
        session = self._session_factory()
        try:
            instance = self._get_by_lookup(session, item_id, lookup_field)
            if instance is None or self._is_deleted(instance):
                return None
            for key, value in self._coerce_values(data).items():
                setattr(instance, key, value)
            session.commit()
            session.refresh(instance)
            return self._to_dict(instance)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def delete(self, table: str, item_id: int | str, *, soft: bool = True, lookup_field: str = "id") -> bool:
        session = self._session_factory()
        try:
            instance = self._get_by_lookup(session, item_id, lookup_field)
            if instance is None:
                return False
            if soft and self._has_deleted_at:
                if getattr(instance, SOFT_DELETE_FIELD, None) is not None:
                    return False
                setattr(instance, SOFT_DELETE_FIELD, datetime.now(timezone.utc))
                session.commit()
            else:
                session.delete(instance)
                session.commit()
            return True
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def restore(self, table: str, item_id: int | str, *, lookup_field: str = "id") -> bool:
        if not self._has_deleted_at:
            return False
        session = self._session_factory()
        try:
            instance = self._get_by_lookup(session, item_id, lookup_field)
            if instance is None:
                return False
            if getattr(instance, SOFT_DELETE_FIELD, None) is None:
                return False
            setattr(instance, SOFT_DELETE_FIELD, None)
            session.commit()
            return True
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _is_deleted(self, instance) -> bool:
        return self._has_deleted_at and getattr(instance, SOFT_DELETE_FIELD, None) is not None

    def _to_dict(self, instance) -> dict[str, Any]:
        data = {}
        for col in instance.__table__.columns:
            value = getattr(instance, col.name, None)
            data[col.name] = self._serialize_value(value)
        return data

    def _serialize_value(self, value) -> Any:
        from datetime import date, datetime, time
        from decimal import Decimal

        if isinstance(value, Enum):
            value = value.value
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
            return value  # a JSON or an array column
        return str(value)
