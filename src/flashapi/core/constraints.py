"""The limits a model declares on its fields, checked the same way for a request, an import and an agent."""

from __future__ import annotations

import re
from enum import Enum
from types import UnionType
from typing import Annotated, Any, Literal, Union, get_args, get_origin


def broken(field, value: Any) -> str | None:
    """What a value breaks, in words for the caller. None when it is fine."""
    limits = field.constraints
    if value is None or not limits:
        return None
    choices = limits.get("enum")
    if choices is not None:
        value = value.value if isinstance(value, Enum) else value
        if value in choices or value in limits.get("enum_names", ()):
            return None
        return f"Must be one of: {', '.join(map(str, choices))}"
    if isinstance(value, (str, list)):
        least, most = limits.get("min_length"), limits.get("max_length")
        what = "characters" if isinstance(value, str) else "items"
        if most is not None and len(value) > most:
            return f"At most {most} {what}"
        if least is not None and len(value) < least:
            return f"At least {least} {what}"
        if isinstance(value, str) and limits.get("pattern") and not re.search(limits["pattern"], value):
            return f"Must match {limits['pattern']}"
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        for name, words, refused in (
            ("min_value", "At least", lambda limit: value < limit), ("max_value", "At most", lambda limit: value > limit),
            ("above", "Must be more than", lambda limit: value <= limit),
            ("below", "Must be less than", lambda limit: value >= limit),
        ):
            if limits.get(name) is not None and refused(limits[name]):
                return f"{words} {limits[name]}"
    return None


def choices(annotation: Any) -> list | None:
    """The values of a Literal or an Enum, optional or not. None for any other annotation."""
    origin = get_origin(annotation)
    if origin is Annotated:
        return choices(get_args(annotation)[0])
    if origin in (Union, UnionType):
        options = [a for a in get_args(annotation) if a is not type(None)]
        return choices(options[0]) if len(options) == 1 else None
    if origin is Literal:
        return [a for a in get_args(annotation) if a is not None]
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        return [member.value for member in annotation]
    return None
