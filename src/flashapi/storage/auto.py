from __future__ import annotations

import json
import sqlite3
import threading
from datetime import date, datetime, time, timezone
from decimal import Decimal
from functools import wraps
from typing import Any
from uuid import UUID

from flashapi.core.listing import beyond_reach
from flashapi.core.schema import FieldType, ModelSchema
from flashapi.core.stats import UNITS
from flashapi.features.filtering import Untranslatable, typed, typed_scope
from flashapi.storage.base import Storage

FIELD_TYPE_TO_SQL = {
    FieldType.STRING: "TEXT",
    FieldType.INTEGER: "INTEGER",
    FieldType.FLOAT: "REAL",
    FieldType.BOOLEAN: "INTEGER",
    FieldType.DATE: "TEXT",
    FieldType.DATETIME: "TEXT",
    FieldType.TIME: "TEXT",
    FieldType.UUID: "TEXT",
    FieldType.JSON: "TEXT",
    FieldType.TEXT: "TEXT",
    FieldType.BINARY: "BLOB",
}


def _validate_identifier(name: str) -> str:
    """Validate and quote a SQL identifier to prevent injection."""
    import re
    if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", name):
        msg = f"Invalid SQL identifier: {name!r}"
        raise ValueError(msg)
    return f'"{name}"'


# stored as text, compared as text
_AS_TEXT = {FieldType.STRING, FieldType.TEXT, FieldType.UUID, FieldType.DATE, FieldType.DATETIME, FieldType.TIME}
_COMPARE = {"eq": "=", "neq": "<>", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}


def _one_at_a_time(method):
    """The threads of the server share one connection: a write and its commit must not mix with another."""
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self.lock:
            return method(self, *args, **kwargs)
    return locked


def _to_sql(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return str(value) if isinstance(value, UUID) else value


def _like(text: str) -> str:
    return text.lower().replace("!", "!!").replace("%", "!%").replace("_", "!_")


class AutoStorage(Storage):
    """SQLite-backed automatic storage with soft-delete support."""

    def __init__(self, database: str = "flashapi.db") -> None:
        self._db_path = database
        self._conn = sqlite3.connect(database, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        # the lower() of SQLite only knows ASCII letters
        self._conn.create_function("flash_lower", 1, lambda v: v.lower() if isinstance(v, str) else v, deterministic=True)
        self.lock = threading.RLock()
        self._types: dict[str, dict[str, FieldType]] = {}  # table -> field -> type
        self._defaults: dict[str, dict[str, Any]] = {}  # table -> field -> value
        self._soft_delete_tables: set[str] = set()
        self._auto_fields: dict[str, list[tuple[str, str]]] = {}  # table -> [(field_name, auto_type)]

    @_one_at_a_time
    def ensure_table(self, schema: ModelSchema, *, soft_delete: bool = True) -> None:
        table = _validate_identifier(schema.plural)
        self._types[schema.plural] = {f.name: f.type for f in schema.fields}
        self._defaults[schema.plural] = {
            f.name: f.default for f in schema.fields
            if isinstance(f.default, (str, int, float, bool, list, dict, date, time, Decimal))
        }
        columns = []
        for field in schema.fields:
            col_name = _validate_identifier(field.name)
            if field.primary_key:
                columns.append(f"{col_name} INTEGER PRIMARY KEY AUTOINCREMENT")
            else:
                sql_type = FIELD_TYPE_TO_SQL.get(field.type, "TEXT")
                not_null = " NOT NULL" if field.required else ""
                columns.append(f"{col_name} {sql_type}{not_null}")

        if soft_delete:
            columns.append('"deleted_at" TEXT')
            self._soft_delete_tables.add(schema.plural)

        auto_fields = [(f.name, f.auto) for f in schema.fields if f.auto]
        if auto_fields:
            self._auto_fields[schema.plural] = auto_fields

        sql = f"CREATE TABLE IF NOT EXISTS {table} ({', '.join(columns)})"
        self._conn.execute(sql)
        self._conn.commit()

    def _generate_auto_value(self, auto_type: str) -> Any:
        import uuid
        if auto_type == "uuid":
            return str(uuid.uuid4())
        if auto_type == "datetime":
            return datetime.now(timezone.utc).isoformat()
        if auto_type == "date":
            return datetime.now(timezone.utc).date().isoformat()
        return None

    @_one_at_a_time
    def create(self, table: str, data: dict[str, Any]) -> dict[str, Any]:
        data = {**self._defaults.get(table, {}), **data}
        for field_name, auto_type in self._auto_fields.get(table, []):
            if field_name not in data:
                data[field_name] = self._generate_auto_value(auto_type)

        safe_table = _validate_identifier(table)
        columns = [_validate_identifier(k) for k in data]
        placeholders = ", ".join(["?"] * len(columns))
        col_names = ", ".join(columns)
        values = [_to_sql(v) for v in data.values()]

        cursor = self._conn.execute(
            f"INSERT INTO {safe_table} ({col_names}) VALUES ({placeholders})", values,
        )
        self._conn.commit()

        item_id = cursor.lastrowid
        return self._strip_internal(self._get_raw(table, item_id), table)

    @_one_at_a_time
    def get(self, table: str, item_id: int | str, *, lookup_field: str = "id") -> dict[str, Any] | None:
        row = self._get_raw(table, item_id, lookup_field=lookup_field)
        if row is None:
            return None
        if table in self._soft_delete_tables and row.get("deleted_at"):
            return None
        return self._strip_internal(row, table)

    @_one_at_a_time
    def _get_raw(self, table: str, item_id: int | str, *, lookup_field: str = "id") -> dict[str, Any] | None:
        safe_table = _validate_identifier(table)
        safe_field = _validate_identifier(lookup_field)
        try:
            row = self._conn.execute(f"SELECT * FROM {safe_table} WHERE {safe_field} = ?", (item_id,)).fetchone()
        except OverflowError:
            return None  # no id is that large
        if row is None:
            return None
        return dict(row)

    @_one_at_a_time
    def list_all(self, table: str, *, include_deleted: bool = False, only_deleted: bool = False) -> list[dict[str, Any]]:
        safe_table = _validate_identifier(table)
        if table in self._soft_delete_tables:
            if only_deleted:
                cursor = self._conn.execute(
                    f"SELECT * FROM {safe_table} WHERE deleted_at IS NOT NULL",
                )
            elif not include_deleted:
                cursor = self._conn.execute(
                    f"SELECT * FROM {safe_table} WHERE deleted_at IS NULL",
                )
            else:
                cursor = self._conn.execute(f"SELECT * FROM {safe_table}")
        else:
            cursor = self._conn.execute(f"SELECT * FROM {safe_table}")
        return [self._strip_internal(dict(row), table) for row in cursor.fetchall()]

    @_one_at_a_time
    def get_any(self, table: str, item_id: int | str, *, lookup_field: str = "id") -> dict[str, Any] | None:
        row = self._get_raw(table, item_id, lookup_field=lookup_field)
        return None if row is None else self._strip_internal(row, table)

    def _kind(self, table: str, name: str) -> FieldType:
        kind = self._types.get(table, {}).get(name)
        if kind in _AS_TEXT:
            return FieldType.STRING
        if kind in (FieldType.INTEGER, FieldType.FLOAT, FieldType.BOOLEAN):
            return kind
        raise Untranslatable

    def _condition(self, table: str, f) -> tuple[str, list]:
        kind, column = self._kind(table, f.field), _validate_identifier(f.field)
        if f.op == "isnull":
            return f"{column} IS {'' if f.value.lower() in ('true', '1', 'yes') else 'NOT '}NULL", []
        if f.op in ("contains", "startswith", "endswith"):
            if kind != FieldType.STRING:
                raise Untranslatable
            before, after = "%" * (f.op != "startswith"), "%" * (f.op != "endswith")
            return f"flash_lower({column}) LIKE ? ESCAPE '!'", [before + _like(f.value) + after]
        if f.op == "in":
            values = [typed(kind, part.strip()) for part in f.value.split(",")]
            if len(values) > 500:
                raise Untranslatable  # SQLite limits the number of values of a statement
            return f"{column} IN ({', '.join('?' * len(values))})", values
        return f"{column} {_COMPARE[f.op]} ?", [typed(kind, f.value)]

    def _source(self, table: str, query) -> tuple[str, list]:
        """FROM and WHERE of what a query matches, with the values. Raises Untranslatable."""
        where, values = [], []
        for f in query.filters:
            condition, bound = self._condition(table, f)
            where.append(condition)
            values += bound
        for name, value in query.scope.items():
            where.append(f"{_validate_identifier(name)} = ?")
            values.append(typed_scope(self._kind(table, name), value))
        if query.search:
            found = [f"flash_lower({_validate_identifier(name)}) LIKE ? ESCAPE '!'" for name in query.search_fields]
            where.append(f"({' OR '.join(found)})" if found else "0")
            values += [f"%{_like(query.search)}%"] * len(found)
        if table in self._soft_delete_tables:
            where.append(f"deleted_at IS {'NOT ' if query.only_deleted else ''}NULL")
        return f"FROM {_validate_identifier(table)}" + (f" WHERE {' AND '.join(where)}" if where else ""), values

    @_one_at_a_time
    def query(self, table: str, query) -> tuple[list[dict[str, Any]], int] | None:
        try:
            source, values = self._source(table, query)
            order = "rowid"
            if query.sort:
                name, descending = query.sort
                self._kind(table, name)
                column = _validate_identifier(name)
                order = f"{column} IS NULL, {column} {'DESC' if descending else 'ASC'}, rowid"
        except Untranslatable:
            return None
        total = self._conn.execute(f"SELECT COUNT(*) {source}", values).fetchone()[0]
        if beyond_reach(query):
            return [], total
        page = "" if query.limit is None else f" LIMIT {int(query.limit)} OFFSET {int(query.offset)}"
        rows = self._conn.execute(f"SELECT * {source} ORDER BY {order}{page}", values).fetchall()
        return [self._strip_internal(dict(row), table) for row in rows], total

    @_one_at_a_time
    def stats(self, table: str, plan) -> list[tuple] | None:
        try:
            source, values = self._source(table, plan.query)
            kind = self._kind(table, plan.group) if plan.group else None
            for _, field in plan.metrics:
                self._kind(table, field)
        except Untranslatable:
            return None
        group = _validate_identifier(plan.group) if plan.group else "NULL"
        if plan.unit:
            group = f"substr({group}, 1, {UNITS[plan.unit]})"
        figures = [group, "COUNT(*)", *(f"{f.upper()}({_validate_identifier(name)})" for f, name in plan.metrics)]
        order = figures[plan.order]
        sql = f"SELECT {', '.join(figures)} {source}"
        if plan.group:
            sql += (f" GROUP BY {group} ORDER BY {order} IS NULL, {order} {'DESC' if plan.descending else 'ASC'}, "
                    f"{group} IS NULL, {group} LIMIT {int(plan.limit) + 1}")
        rows = [tuple(row) for row in self._conn.execute(sql, values)]
        if kind == FieldType.BOOLEAN:
            rows = [(None if group is None else bool(group), *figures) for group, *figures in rows]
        return rows

    @_one_at_a_time
    def update(self, table: str, item_id: int | str, data: dict[str, Any], *, lookup_field: str = "id") -> dict[str, Any] | None:
        if not self.get(table, item_id, lookup_field=lookup_field):
            return None

        safe_table = _validate_identifier(table)
        safe_field = _validate_identifier(lookup_field)
        set_clause = ", ".join([f"{_validate_identifier(k)} = ?" for k in data])
        values = [*(_to_sql(v) for v in data.values()), item_id]

        self._conn.execute(f"UPDATE {safe_table} SET {set_clause} WHERE {safe_field} = ?", values)
        self._conn.commit()
        return self.get(table, item_id, lookup_field=lookup_field)

    @_one_at_a_time
    def delete(self, table: str, item_id: int | str, *, soft: bool = True, lookup_field: str = "id") -> bool:
        raw = self._get_raw(table, item_id, lookup_field=lookup_field)
        if raw is None:
            return False
        if table in self._soft_delete_tables and raw.get("deleted_at"):
            return False

        safe_table = _validate_identifier(table)
        safe_field = _validate_identifier(lookup_field)
        if soft and table in self._soft_delete_tables:
            now = datetime.now(timezone.utc).isoformat()
            self._conn.execute(
                f"UPDATE {safe_table} SET deleted_at = ? WHERE {safe_field} = ?", (now, item_id),
            )
        else:
            self._conn.execute(f"DELETE FROM {safe_table} WHERE {safe_field} = ?", (item_id,))
        self._conn.commit()
        return True

    @_one_at_a_time
    def restore(self, table: str, item_id: int | str, *, lookup_field: str = "id") -> bool:
        if table not in self._soft_delete_tables:
            return False
        raw = self._get_raw(table, item_id, lookup_field=lookup_field)
        if raw is None or not raw.get("deleted_at"):
            return False

        safe_table = _validate_identifier(table)
        safe_field = _validate_identifier(lookup_field)
        self._conn.execute(
            f"UPDATE {safe_table} SET deleted_at = NULL WHERE {safe_field} = ?", (item_id,),
        )
        self._conn.commit()
        return True

    def bulk_create(self, table: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [self.create(table, item) for item in items]

    def _strip_internal(self, row: dict, table: str) -> dict:
        if table in self._soft_delete_tables:
            row.pop("deleted_at", None)
        for name, kind in self._types.get(table, {}).items():
            if kind == FieldType.BOOLEAN and row.get(name) is not None:
                row[name] = bool(row[name])  # SQLite keeps 0 and 1
            elif kind == FieldType.JSON and isinstance(row.get(name), str):
                try:
                    row[name] = json.loads(row[name])
                except ValueError:
                    pass  # plain text, written before this field held JSON
        return row

    def close(self) -> None:
        self._conn.close()
