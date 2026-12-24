from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class Storage(ABC):
    @abstractmethod
    def create(self, table: str, data: dict[str, Any]) -> dict[str, Any]:
        ...

    @abstractmethod
    def get(self, table: str, item_id: int | str, *, lookup_field: str = "id") -> dict[str, Any] | None:
        ...

    @abstractmethod
    def list_all(self, table: str, *, include_deleted: bool = False, only_deleted: bool = False) -> list[dict[str, Any]]:
        ...

    def query(self, table: str, query) -> tuple[list[dict[str, Any]], int] | None:
        """The page and the total of a core.listing.Query, or None to have the records filtered in Python."""
        return None

    def stats(self, table: str, plan) -> list[tuple] | None:
        """The rows (group, count, metrics...) of a core.stats.Plan, one more than its limit when there are more.
        None to have them made in Python."""
        return None

    def get_any(self, table: str, item_id: int | str, *, lookup_field: str = "id") -> dict[str, Any] | None:
        """Like get, soft-deleted records included."""
        records = self.list_all(table, include_deleted=True)
        return next((r for r in records if str(r.get(lookup_field)) == str(item_id)), None)

    @abstractmethod
    def update(self, table: str, item_id: int | str, data: dict[str, Any], *, lookup_field: str = "id") -> dict[str, Any] | None:
        ...

    @abstractmethod
    def delete(self, table: str, item_id: int | str, *, soft: bool = True, lookup_field: str = "id") -> bool:
        ...

    def restore(self, table: str, item_id: int | str, *, lookup_field: str = "id") -> bool:
        return False

    def bulk_create(self, table: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [self.create(table, item) for item in items]
