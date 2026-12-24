"""Figures about the records a list would show: how many, their sum, average, smallest and largest, per group.

The groups are counted in SQL. When the storage cannot (see listing.py), the same figures are made here.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from flashapi.core.listing import Query, build_query, matching
from flashapi.core.problem import FlashAPIError
from flashapi.core.schema import FieldType, ModelSchema
from flashapi.core.visibility import response_fields

FUNCTIONS = ("sum", "avg", "min", "max")
UNITS = {"year": 4, "month": 7, "day": 10}  # how much of 2026-12-24 is kept
DEFAULT_GROUPS = 100
MAX_GROUPS = 1000
PARAMETERS = ("groupBy", "metrics", "sort", "size", "deleted")

_NUMBERS = {FieldType.INTEGER, FieldType.FLOAT}
_DATES = {FieldType.DATE, FieldType.DATETIME}
_GROUPS = _NUMBERS | _DATES | {FieldType.STRING, FieldType.BOOLEAN, FieldType.UUID}


@dataclass
class Plan:
    group: str | None
    unit: str | None  # year, month or day, for a date
    metrics: list[tuple[str, str]]  # (function, field)
    order: int  # what sorts the rows: 0 the group, 1 the count, then the metrics
    descending: bool
    latest: bool  # the most recent dates are kept, and shown in the order of time
    limit: int
    query: Query

    def key(self) -> str:
        own = [self.group, self.unit, self.metrics, self.order, self.descending, self.latest, self.limit]
        return f"stats:{json.dumps(own)}:{self.query.key()}"


def groupable(schema: ModelSchema) -> list[str]:
    visible = response_fields(schema)
    return sorted(f.name for f in schema.fields if f.name in visible and f.type in _GROUPS)


def measurable(schema: ModelSchema) -> list[str]:
    """The numbers. A key is one as well, but its sum says nothing."""
    visible = response_fields(schema)
    return sorted(
        f.name for f in schema.fields
        if f.name in visible and f.type in _NUMBERS and not f.primary_key and not f.relation
    )


def _refuse(parameter: str, value: str, available) -> FlashAPIError:
    code = "UNSUPPORTED_SORT" if parameter == "sort" else "INVALID_PARAMETER"
    return FlashAPIError(code, f"{parameter} cannot be '{value}'. Available: {', '.join(available) or 'none'}")


def plan(schema: ModelSchema, params: dict, *, scope: dict | None = None) -> Plan:
    """What a request asks for. Raises FlashAPIError for a name that is not a visible field of the right type."""
    options = {name: str(params.get(name) or "").strip() for name in PARAMETERS}
    group, unit = _group(schema, options["groupBy"])
    metrics = _metrics(schema, options["metrics"])
    names = ["group"] * bool(group) + ["count"] + [f"{function}:{field}" for function, field in metrics]
    sort, _, direction = options["sort"].partition(",")
    if sort and sort not in names:
        raise _refuse("sort", sort, names)
    try:
        limit = min(max(1, int(options["size"] or DEFAULT_GROUPS)), MAX_GROUPS)
    except ValueError:
        raise FlashAPIError("INVALID_PARAMETER", "size must be a number") from None
    latest = unit is not None and not sort
    return Plan(
        group, unit, metrics,
        order=(["group", *names[bool(group):]].index(sort) if sort else int(unit is None)),
        descending=direction.strip().lower() == "desc" if sort else True,
        latest=latest, limit=limit,
        query=build_query(
            schema, {k: v for k, v in params.items() if k not in PARAMETERS}, scope=scope,
            only_deleted=options["deleted"].lower() == "true" and schema.soft_delete,
        ),
    )


def _group(schema: ModelSchema, asked: str) -> tuple[str | None, str | None]:
    if not asked:
        return None, None
    name, _, unit = asked.partition(":")
    kind = next((f.type for f in schema.fields if f.name == name), None)
    if name not in groupable(schema):
        raise _refuse("groupBy", asked, groupable(schema))
    if kind not in _DATES:
        if unit:
            raise _refuse("groupBy", asked, [name])
        return name, None
    if unit and unit not in UNITS:
        raise _refuse("groupBy", asked, [f"{name}:{u}" for u in UNITS])
    return name, unit or "day"


def _metrics(schema: ModelSchema, asked: str) -> list[tuple[str, str]]:
    metrics: list[tuple[str, str]] = []
    for part in filter(None, (p.strip() for p in asked.split(","))):
        function, _, field = part.partition(":")
        if part == "count":  # always there
            continue
        if function not in FUNCTIONS or field not in measurable(schema):
            raise _refuse("metrics", part, [f"{f}:{name}" for name in measurable(schema) for f in FUNCTIONS])
        if (function, field) not in metrics:
            metrics.append((function, field))
    return metrics


def stats(storage, schema: ModelSchema, plan: Plan, *, cached: bool = False) -> dict:
    """{"data": [{"group", "count", "sum": {field: ...}, ...}], "meta": {"total", "truncated"}}"""
    def load() -> tuple[list[dict], int]:
        rows = storage.stats(schema.plural, plan)
        if rows is None:
            rows = _compute(matching(storage, schema, plan.query), plan)
        if len(rows) <= plan.limit:
            return _present(schema, plan, rows), sum(row[1] for row in rows)
        everything = Plan(None, None, [], 1, True, False, 1, plan.query)
        [(_, total)] = storage.stats(schema.plural, everything) or _compute(
            matching(storage, schema, plan.query), everything)
        return _present(schema, plan, rows), total

    rows, total = storage.cached_query(schema.plural, plan, load) if cached else load()
    shown = rows[:plan.limit]
    if plan.latest:
        shown = [r for r in reversed(shown) if r["group"] is not None] + [r for r in shown if r["group"] is None]
    return {"data": shown, "meta": {"total": total, "truncated": len(rows) > plan.limit}}


def answer(access, schema: ModelSchema, user, role: str, params: dict) -> dict:
    """What the route shows to a caller that authorize() accepted for the list."""
    asked = plan(schema, params, scope=access.scope(user, role, schema))
    return stats(access.storages[schema.plural], schema, asked, cached=True)


def _present(schema: ModelSchema, plan: Plan, rows: list[tuple]) -> list[dict]:
    whole = {f.name for f in schema.fields if f.type == FieldType.INTEGER}
    shown = []
    for group, count, *values in rows:
        row: dict[str, Any] = {"group": group} if plan.group else {}
        row["count"] = count
        for (function, field), value in zip(plan.metrics, values):
            if value is not None:
                value = int(value) if field in whole and function != "avg" else float(value)
            row.setdefault(function, {})[field] = value
        shown.append(row)
    return shown


def label(parts) -> str | None:
    """2026, 2026-12 or 2026-12-24 from the numbers a database gives."""
    if parts[0] is None:
        return None
    return "-".join(f"{int(part):0{4 if i == 0 else 2}d}" for i, part in enumerate(parts))


def _compute(items: list[dict], plan: Plan) -> list[tuple]:
    groups: dict[Any, list[dict]] = {} if plan.group else {None: []}
    for item in items:
        value = item.get(plan.group) if plan.group else None
        if plan.unit and value is not None:
            value = (value.isoformat() if isinstance(value, (date, datetime)) else str(value))[:UNITS[plan.unit]]
        groups.setdefault(value, []).append(item)
    rows = []
    for group, members in groups.items():
        row = [group, len(members)]
        for function, field in plan.metrics:
            known = [m[field] for m in members if m.get(field) is not None]
            row.append(None if not known else {
                "sum": sum, "min": min, "max": max, "avg": lambda v: sum(v) / len(v),
            }[function](known))
        rows.append(tuple(row))
    # the same order as the storages: a missing value last, then the groups
    rows = sorted(rows, key=lambda r: (r[0] is None, "" if r[0] is None else r[0]))
    known = [r for r in rows if r[plan.order] is not None]
    known.sort(key=lambda r: r[plan.order], reverse=plan.descending)
    return (known + [r for r in rows if r[plan.order] is None])[:plan.limit + 1]
