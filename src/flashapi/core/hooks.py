"""Code of the application, run before and after the writes of FlashAPI.

    hooks = Hooks()

    @hooks.before("create", Product)
    def slug(change):
        change.data["slug"] = slugify(change.data["name"])

    @hooks.after("update", Order)
    def tell(change):
        if change.old["status"] != change.record["status"]:
            mail(change.record["customer_id"])

    FlashAPI([Product, Order], hooks=hooks)

They run for every write: the routes, the bulk routes, an import, an AI agent and FlashOperations.
"""

from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from flashapi.core.schema import FlashAPIConfigError

if TYPE_CHECKING:
    from collections.abc import Callable

ACTIONS = ("create", "update", "delete")


@dataclass
class Change:
    """One write.

    action:  "create", "update" or "delete".
    entity:  the name of the model.
    user:    the caller, as your auth backend gives it. None for a job, or without a backend.
    data:    what will be written. Change it in a `before` hook.
    record:  the record: as it is now in a `before` hook (None for a create), as it was written in an `after` hook.
    old:     the record before an update, in an `after` hook.
    dry_run: nothing will be written, the caller only asks whether it would be accepted.
    """

    action: str
    entity: str
    user: Any = None
    data: dict = field(default_factory=dict)
    record: dict | None = None
    old: dict | None = None
    dry_run: bool = False


class Hooks:
    def __init__(self) -> None:
        self._all: list[tuple[str, str, tuple, Callable]] = []

    def before(self, action: str, *entities) -> Callable:
        """Runs before the values are checked and written. Raise FlashAPIError to refuse. No model: all of them."""
        return self._adding("before", action, entities)

    def after(self, action: str, *entities) -> Callable:
        """Runs once the write is done. It cannot be undone: an error here goes to the log, not to the caller."""
        return self._adding("after", action, entities)

    def _adding(self, moment: str, action: str, entities: tuple) -> Callable:
        if action not in ACTIONS:
            raise FlashAPIConfigError(f'A hook is for "create", "update" or "delete", not {action!r}')

        def add(function: Callable) -> Callable:
            if inspect.iscoroutinefunction(function):
                raise FlashAPIConfigError(f"The hook {function.__name__} cannot be async: writes run in a thread")
            self._all.append((moment, action, entities, function))
            return function

        return add

    def bind(self, find: Callable[[Any], Any]) -> BoundHooks:
        """The hooks by model. `find` gives the schema of a model."""
        bound = BoundHooks()
        for moment, action, entities, function in self._all:
            schemas = [find(entity) for entity in entities]
            if None in schemas:
                unknown = entities[schemas.index(None)]
                raise FlashAPIConfigError(f"The hook {function.__name__} is for {unknown!r}, which is not a model of this FlashAPI")
            bound.add(moment, action, [schema.name for schema in schemas] or [None], function)
        return bound


class BoundHooks:
    def __init__(self) -> None:
        self._found: list[tuple[str, str, list, Callable]] = []

    def add(self, moment: str, action: str, names: list, function: Callable) -> None:
        self._found.append((moment, action, names, function))

    def _of(self, moment: str, change: Change):
        return [f for m, a, names, f in self._found
                if m == moment and a == change.action and (None in names or change.entity in names)]

    def before(self, change: Change) -> dict:
        """Returns what is to be written."""
        for function in self._of("before", change):
            function(change)
        return change.data

    def after(self, change: Change) -> None:
        for function in self._of("after", change):
            try:
                function(change)
            except Exception:
                logging.getLogger("flashapi").exception("The hook %s failed, the write is kept", function.__name__)
