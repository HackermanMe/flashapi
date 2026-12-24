from __future__ import annotations

from typing import Any


def parse_sort(sort: str | None) -> tuple[str, bool] | None:
    """'price,desc' as (field, descending)."""
    if not sort or not sort.strip():
        return None
    name, _, direction = sort.partition(",")
    return name.strip(), direction.strip().lower() == "desc"


def apply_sorting(
    items: list[dict[str, Any]],
    sort: str | None,
    valid_fields: set[str],
) -> list[dict[str, Any]]:
    """Sort items by field. Format: 'field,asc' or 'field,desc'."""
    parsed = parse_sort(sort)
    if parsed is None or parsed[0] not in valid_fields:
        return items
    field_name, descending = parsed

    # a missing value compares with nothing: those records come last
    known = [item for item in items if item.get(field_name) is not None]
    unknown = [item for item in items if item.get(field_name) is None]
    return sorted(known, key=lambda x: x[field_name], reverse=descending) + unknown
