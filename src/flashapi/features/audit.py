"""Audit trail: who created, updated and deleted what, with the fields that changed.

The entries live in the table flash_audit_log, in the database of the application. It is created at
the first use. An entry is written right after its record, in a transaction of its own.
"""

from __future__ import annotations

import json
import threading
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any

TABLE = "flash_audit_log"

# What made the write when it is not a plain request, "mcp: <client>" for an agent
via: ContextVar[str] = ContextVar("flashapi_via", default="")


class Audit:
    """The part every database shares. Subclasses know how to create the table, insert and select."""

    def __init__(self) -> None:
        self._ready = False
        self._lock = threading.RLock()

    def ready(self) -> None:
        """Creates the table if needed. Called before a write, so that nothing is changed if it cannot be."""
        if self._ready:
            return
        with self._lock:
            if not self._ready:
                try:
                    self._ready = self._create_table()
                except Exception as e:
                    msg = f"The audit table {TABLE} cannot be created. Create it yourself, or pass audit=False."
                    raise RuntimeError(msg) from e

    def record(self, action: str, entity_type: str, entity_id: str | int, *, performed_by: str = "",
               old_data: dict | None = None, new_data: dict | None = None) -> None:
        self.ready()
        changes = _diff(old_data, new_data) if action == "UPDATE" and old_data and new_data else None
        self._insert({
            "action": action, "entity_type": entity_type, "entity_id": str(entity_id),
            "timestamp": datetime.now(timezone.utc).isoformat(), "performed_by": str(performed_by or ""),
            "via": via.get(), "changes": json.dumps(changes, default=str) if changes else None,
        })

    def get_history(self, entity_type: str, entity_id: str | int) -> list[dict[str, Any]]:
        self.ready()
        return [
            {
                "action": row["action"], "entityType": row["entity_type"], "entityId": row["entity_id"],
                "timestamp": row["timestamp"], "performedBy": row["performed_by"], "via": row["via"] or "",
                "changes": json.loads(row["changes"]) if row["changes"] else None,
            }
            for row in self._select(entity_type, str(entity_id))
        ]

    def _create_table(self) -> bool:
        """Returns whether the table is there for good (not in a transaction that may still be undone)."""
        raise NotImplementedError

    def _insert(self, row: dict) -> None:
        raise NotImplementedError

    def _select(self, entity_type: str, entity_id: str):
        raise NotImplementedError


def _diff(old: dict, new: dict) -> dict:
    return {
        key: {"from": old.get(key), "to": new.get(key)}
        for key in sorted(old.keys() | new.keys()) if key != "id" and old.get(key) != new.get(key)
    }


class AuditLog(Audit):
    """In the SQLite file of the built-in storage."""

    def __init__(self, conn, lock=None) -> None:
        super().__init__()
        self._conn = conn
        self._lock = lock or self._lock  # the connection is shared with the storage, and so is its lock

    def _create_table(self) -> bool:
        self._conn.execute(f"""
            CREATE TABLE IF NOT EXISTS {TABLE} (
                id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT NOT NULL, entity_type TEXT NOT NULL,
                entity_id TEXT NOT NULL, timestamp TEXT NOT NULL, performed_by TEXT DEFAULT '',
                via TEXT DEFAULT '', changes TEXT
            )
        """)
        if "via" not in {column[1] for column in self._conn.execute(f"PRAGMA table_info({TABLE})")}:
            self._conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN via TEXT DEFAULT ''")  # a table of 0.5
        self._conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{TABLE}_entity ON {TABLE} (entity_type, entity_id)")
        self._conn.commit()
        return True

    def _insert(self, row: dict) -> None:
        with self._lock:
            self._conn.execute(
                f"INSERT INTO {TABLE} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()),
            )
            self._conn.commit()

    def _select(self, entity_type: str, entity_id: str):
        with self._lock:
            return self._conn.execute(
                f"SELECT * FROM {TABLE} WHERE entity_type = ? AND entity_id = ? ORDER BY id DESC", (entity_type, entity_id),
            ).fetchall()


class SQLAlchemyAuditLog(Audit):
    def __init__(self, engine) -> None:
        import sqlalchemy as sa

        super().__init__()
        self._engine = engine
        self._table = sa.Table(
            TABLE, sa.MetaData(),  # its own metadata: it does not show in the models of the application
            sa.Column("id", sa.BigInteger().with_variant(sa.Integer, "sqlite"), primary_key=True),
            sa.Column("action", sa.String(20), nullable=False),
            sa.Column("entity_type", sa.String(100), nullable=False),
            sa.Column("entity_id", sa.String(150), nullable=False),
            sa.Column("timestamp", sa.String(40), nullable=False),
            sa.Column("performed_by", sa.String(255)),
            sa.Column("via", sa.String(255)),
            sa.Column("changes", sa.Text),
            sa.Index(f"idx_{TABLE}_entity", "entity_type", "entity_id"),
        )

    def _create_table(self) -> bool:
        try:
            self._table.create(self._engine, checkfirst=True)
        except Exception:
            # another process may have created it in the meantime
            self._table.create(self._engine, checkfirst=True)
        return True

    def _insert(self, row: dict) -> None:
        with self._engine.begin() as connection:
            connection.execute(self._table.insert().values(**row))

    def _select(self, entity_type: str, entity_id: str):
        from sqlalchemy import select

        entry = self._table.c
        found = select(self._table).where(entry.entity_type == entity_type, entry.entity_id == entity_id)
        with self._engine.connect() as connection:
            return connection.execute(found.order_by(entry.id.desc())).mappings().all()


class DjangoAuditLog(Audit):
    def __init__(self) -> None:
        super().__init__()
        self._model = _django_model()

    def _create_table(self) -> bool:
        from django.db import connections, router, transaction

        connection = connections[router.db_for_write(self._model)]
        if TABLE not in connection.introspection.table_names():
            # the statements of a migration, run without one: SQLite refuses a schema editor in a transaction
            editor = connection.schema_editor()
            editor.deferred_sql = []
            sql, params = editor.table_sql(self._model)
            try:
                with transaction.atomic(using=connection.alias), connection.cursor() as cursor:
                    cursor.execute(sql, params or None)
                    for index in self._model._meta.indexes:
                        cursor.execute(str(index.create_sql(self._model, editor)))
            except Exception:
                if TABLE not in connection.introspection.table_names():  # else another process created it
                    raise
        return not connection.in_atomic_block

    def _insert(self, row: dict) -> None:
        self._model.objects.create(**row)

    def _select(self, entity_type: str, entity_id: str):
        return self._model.objects.filter(entity_type=entity_type, entity_id=entity_id).order_by("-pk").values()


def _django_model():
    from django.apps import apps
    from django.db import models

    try:
        return apps.get_registered_model("flashapi", "FlashAuditEntry")
    except LookupError:
        pass

    class FlashAuditEntry(models.Model):
        id = models.BigAutoField(primary_key=True)
        action = models.CharField(max_length=20)
        entity_type = models.CharField(max_length=100)
        entity_id = models.CharField(max_length=150)
        timestamp = models.CharField(max_length=40)
        performed_by = models.CharField(max_length=255, blank=True)
        via = models.CharField(max_length=255, blank=True)
        changes = models.TextField(null=True)

        class Meta:
            app_label = "flashapi"
            db_table = TABLE
            managed = False
            indexes = [models.Index(fields=["entity_type", "entity_id"], name="idx_flash_audit_entity")]  # noqa: RUF012

    return FlashAuditEntry
