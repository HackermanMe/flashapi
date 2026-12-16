from __future__ import annotations

from datetime import date, datetime, time, timezone
from typing import Any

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

        coerced = {}
        for key, value in data.items():
            if value is None:
                coerced[key] = None
                continue

            col_type = self._column_types.get(key)
            if col_type is None:
                coerced[key] = value
                continue

            if isinstance(col_type, DateTime) and isinstance(value, str):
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
        import uuid as uuid_mod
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
        if isinstance(value, uuid_mod.UUID):
            return str(value)
        return str(value)
