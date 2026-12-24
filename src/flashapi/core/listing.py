"""One way to list the records of a model, whatever asks for them: a route, an export, your code or an agent.

The storage answers in SQL when it can say the same thing as the Python rules below. When it cannot
(a type it does not know, a value that does not fit the column), it returns None and the records are
read and filtered here: slower, same answer.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any

from flashapi.core.access import queryable_fields
from flashapi.core.problem import FlashAPIError
from flashapi.core.schema import FieldType, ModelSchema
from flashapi.features.filtering import Filter, check_values, keep, parse_filters
from flashapi.features.search import apply_search
from flashapi.features.sorting import apply_sorting, parse_sort

_FURTHEST = 2**31  # past it a database may refuse the offset, and there is nothing to show


@dataclass
class Query:
    filters: list[Filter] = field(default_factory=list)
    search: str | None = None
    search_fields: list[str] = field(default_factory=list)
    sort: tuple[str, bool] | None = None  # (field, descending)
    scope: dict[str, Any] = field(default_factory=dict)
    only_deleted: bool = False
    offset: int = 0
    limit: int | None = None  # None: every record

    def key(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, default=repr)


def available_fields(schema: ModelSchema) -> set[str]:
    """What a list can filter and sort on."""
    return queryable_fields(schema) | {f.name for f in schema.fields if f.primary_key}


def build_query(schema: ModelSchema, params: dict, *, scope: dict | None = None, only_deleted: bool = False,
                page: int = 0, size: int | None = None) -> Query:
    """The query of a request. Raises FlashAPIError for a filter or a sort that names no visible field,
    or a value its field can never hold."""
    fields = available_fields(schema)
    filters, unknown = parse_filters(params, fields)
    sort = parse_sort(params.get("sort"))
    if schema.strict_filters:
        # ignored in silence, a typo would answer with every record
        available = ", ".join(sorted(fields))
        if unknown:
            raise FlashAPIError("UNKNOWN_FILTER", f"Unknown filter: {unknown[0]}. Available: {available}")
        if sort and sort[0] not in fields:
            raise FlashAPIError("UNSUPPORTED_SORT", f"Cannot sort on {sort[0]}. Available: {available}")
        check_values(filters, {f.name: f.type for f in schema.fields})
    text = {f.name for f in schema.fields if f.type in (FieldType.STRING, FieldType.TEXT)}
    return Query(
        filters=filters, search=params.get("search") or None, search_fields=sorted(queryable_fields(schema) & text),
        sort=sort if sort and sort[0] in fields else None, scope=scope or {}, only_deleted=only_deleted,
        offset=page * (size or 0), limit=size,
    )


def answer(access, schema: ModelSchema, user, role: str, params: dict, *, page: int = 0, size: int | None = None,
           deleted: bool = False, cached: bool = False, parent: tuple[str, Any] | None = None) -> tuple[list[dict], int]:
    """What a route shows of a model to a caller that authorize() accepted. `parent` is the (foreign key, id)
    of a nested list."""
    query = build_query(
        schema, params, scope=access.scope(user, role, schema), only_deleted=deleted and schema.soft_delete,
        page=page, size=size,
    )
    if parent:
        query.filters.append(Filter(parent[0], "eq", str(parent[1])))
    return fetch(access.storages[schema.plural], schema, query, cached=cached)


def fetch(storage, schema: ModelSchema, query: Query, *, cached: bool = False) -> tuple[list[dict], int]:
    """The records of the page and how many match in all."""
    if cached:
        return storage.cached_query(schema.plural, query, lambda: _fetch(storage, schema, query))
    return _fetch(storage, schema, query)


def _fetch(storage, schema: ModelSchema, query: Query) -> tuple[list[dict], int]:
    answer = storage.query(schema.plural, query)
    if answer is not None:
        return answer
    items = matching(storage, schema, query)
    if query.sort:
        name, descending = query.sort
        items = apply_sorting(items, f"{name},{'desc' if descending else 'asc'}", {name})
    end = None if query.limit is None else query.offset + query.limit
    return items[query.offset:end], len(items)


def matching(storage, schema: ModelSchema, query: Query) -> list[dict]:
    """Every record of the query, read and filtered here."""
    items = [
        item for item in storage.list_all(schema.plural, only_deleted=query.only_deleted)
        if all(item.get(k) == v for k, v in query.scope.items()) and keep(item, query.filters)
    ]
    return apply_search(items, query.search, set(query.search_fields))


def beyond_reach(query: Query) -> bool:
    return query.offset >= _FURTHEST
