from __future__ import annotations

from datetime import date, datetime, time
from math import isfinite
from typing import Any, NamedTuple
from uuid import UUID

from flashapi.core.problem import FlashAPIError
from flashapi.core.schema import FieldType

RESERVED_PARAMS = {"page", "size", "sort", "search", "deleted", "expand", "format", "fields"}

OPERATORS = frozenset({
    "eq", "neq", "gt", "gte", "lt", "lte",
    "contains", "startswith", "endswith", "isnull", "in",
})


# the code of a value that cannot be read as the type of its field, INVALID_VALUE for the others
UNREADABLE = {
    FieldType.INTEGER: "INVALID_NUMBER", FieldType.FLOAT: "INVALID_NUMBER", FieldType.BOOLEAN: "INVALID_BOOLEAN",
    FieldType.DATE: "INVALID_DATE", FieldType.TIME: "INVALID_TIME", FieldType.DATETIME: "INVALID_DATE_TIME",
}

_COMPARISONS = frozenset({"eq", "neq", "gt", "gte", "lt", "lte", "in"})
_READABLE = frozenset({
    FieldType.INTEGER, FieldType.FLOAT, FieldType.DATE, FieldType.TIME, FieldType.DATETIME, FieldType.UUID,
})


class Filter(NamedTuple):
    field: str
    op: str
    value: str


class Untranslatable(Exception):
    """This value or type cannot go to the database with the same meaning."""


def typed(kind: FieldType, text: str) -> Any:
    """A filter value as the type of its field. Raises Untranslatable."""
    try:
        if kind in (FieldType.STRING, FieldType.TEXT):
            return text
        if kind == FieldType.INTEGER:
            number = int(text)
            if abs(number) >= 2**63:
                raise Untranslatable
            return number
        if kind == FieldType.FLOAT:
            number = float(text)
            if not isfinite(number):
                raise Untranslatable
            return number
        if kind == FieldType.BOOLEAN:
            return text.lower() in ("true", "1", "yes")
        if kind == FieldType.DATE:
            return date.fromisoformat(text)
        if kind == FieldType.DATETIME:
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        if kind == FieldType.TIME:
            return time.fromisoformat(text)
        if kind == FieldType.UUID:
            return UUID(text)
    except ValueError as e:
        raise Untranslatable from e
    raise Untranslatable


def typed_scope(kind: FieldType, value: Any) -> Any:
    """A tenant or owner as the type of its field, only when both really have the same type."""
    if isinstance(value, bool):
        raise Untranslatable
    if kind == FieldType.INTEGER and isinstance(value, int):
        return value
    if kind in (FieldType.STRING, FieldType.TEXT, FieldType.UUID) and isinstance(value, str):
        return typed(kind, value)
    raise Untranslatable


def parse_filters(params: dict[str, str], valid_fields: set[str]) -> tuple[list[Filter], list[str]]:
    """The filters of a request, and the parameters that are neither a filter nor a known option."""
    filters, unknown = [], []
    for key, value in params.items():
        if key in RESERVED_PARAMS:
            continue
        name, op = _parse_filter_key(key)
        if name in valid_fields:
            filters.append(Filter(name, op, value))
        else:
            unknown.append(key)
    return filters, unknown


def check_values(filters: list[Filter], kinds: dict[str, FieldType]) -> None:
    """Raises FlashAPIError for a value the field can never hold: `price.gt=abc` is a mistake, not an empty list."""
    for f in filters:
        kind = kinds.get(f.field)
        if f.op not in _COMPARISONS or kind not in _READABLE:
            continue
        for value in f.value.split(",") if f.op == "in" else [f.value]:
            try:
                typed(kind, value.strip() if f.op == "in" else value)
            except Untranslatable:
                raise FlashAPIError(UNREADABLE.get(kind, "INVALID_VALUE"), f"Cannot read '{value}' for {f.field}") from None


def keep(item: dict[str, Any], filters: list[Filter]) -> bool:
    return all(_match_operator(item.get(f.field), f.op, f.value) for f in filters)


def _parse_filter_key(key: str) -> tuple[str, str]:
    """Parse 'field.operator' into (field_name, operator). Default operator is 'eq'."""
    dot = key.rfind(".")
    if dot > 0 and dot < len(key) - 1:
        possible_op = key[dot + 1:]
        if possible_op in OPERATORS:
            return key[:dot], possible_op
    return key, "eq"


def _convert(value: str, item_value: Any) -> Any:
    """Convert string value to the same type as the item's field value."""
    if item_value is None:
        return value
    target_type = type(item_value)
    if target_type is str:
        return value
    if target_type is int:
        try:
            return int(value)
        except (ValueError, TypeError):
            return value
    if target_type is float:
        try:
            return float(value)
        except (ValueError, TypeError):
            return value
    if target_type is bool:
        return value.lower() in ("true", "1", "yes")
    return value


def _match_operator(item_value: Any, op: str, filter_value: str) -> bool:
    """Evaluate a single filter operator against an item's field value."""
    if op == "isnull":
        is_null = item_value is None
        return is_null if filter_value.lower() in ("true", "1", "yes") else not is_null

    if op == "in":
        parts = [p.strip() for p in filter_value.split(",")]
        str_val = str(item_value) if item_value is not None else ""
        converted = []
        for p in parts:
            converted.append(_convert(p, item_value))
        return item_value in converted or str_val in parts

    if item_value is None:
        return False

    if op == "eq":
        converted = _convert(filter_value, item_value)
        return item_value == converted or str(item_value) == str(filter_value)

    if op == "neq":
        converted = _convert(filter_value, item_value)
        return item_value != converted and str(item_value) != str(filter_value)

    if op == "contains":
        return filter_value.lower() in str(item_value).lower()

    if op == "startswith":
        return str(item_value).lower().startswith(filter_value.lower())

    if op == "endswith":
        return str(item_value).lower().endswith(filter_value.lower())

    # Comparison operators
    converted = _convert(filter_value, item_value)
    try:
        if op == "gt":
            return item_value > converted
        if op == "gte":
            return item_value >= converted
        if op == "lt":
            return item_value < converted
        if op == "lte":
            return item_value <= converted
    except TypeError:
        return False

    return False


def apply_filters(
    items: list[dict[str, Any]],
    filters: dict[str, str],
    valid_fields: set[str],
) -> list[dict[str, Any]]:
    """Filter items using operators: ?field.operator=value (default operator: eq)."""
    parsed, _ = parse_filters(filters, valid_fields)
    return [item for item in items if keep(item, parsed)] if parsed else items
