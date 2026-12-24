"""The bulk writes of the three frameworks."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from flashapi.core.problem import FlashAPIError, explain
from flashapi.core.visibility import filter_response

if TYPE_CHECKING:
    from collections.abc import Callable


def bulk(operations, schema, action: str, items: list, user, parse: Callable[[Any], Any] = lambda key: key) -> dict:
    """Writes each item alone, and says which ones were refused and why. `parse` reads a key of the request."""
    key = schema.lookup_field

    def write(item):
        if action == "delete":
            operations.delete(schema.name, parse(item), user=user)
            return None
        if not isinstance(item, dict):
            raise FlashAPIError("INVALID_VALUE", "Expected a JSON object")
        if action == "create":
            return operations.create(schema.name, item, user=user)
        if item.get(key) is None:
            raise FlashAPIError("IDENTIFIER_REQUIRED", f"Missing identifier: {key}")
        return operations.update(schema.name, parse(item[key]), {k: v for k, v in item.items() if k != key}, user=user)

    data, errors = [], []
    for index, item in enumerate(items):
        try:
            record = write(item)
        except Exception as e:
            refused = explain(e)
            errors.append({"index": index, "code": refused.code, "message": refused.message, **refused.extra})
        else:
            if record is not None:
                data.append(filter_response(record, schema))
    answer = {
        "data": data,
        "meta": {"total": len(items), "succeeded": len(items) - len(errors), "failed": len(errors)},
    }
    if errors:
        answer["errors"] = errors
    return answer
