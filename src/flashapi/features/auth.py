"""Authentication & authorization guard for FlashAPI."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class AuthBackend(ABC):
    """Interface that the developer implements with their auth stack.

    FlashAPI never handles login, tokens, passwords, or OAuth flows.
    It only asks: who is this user, and what can they do?
    """

    @abstractmethod
    def authenticate(self, request) -> Any | None:
        """Return the user object if authenticated, None otherwise.

        The request object is framework-specific (Django HttpRequest, Flask request, etc.).
        """
        ...

    def get_role(self, user) -> str:
        """Return the user's role as a string.

        Built-in roles (ordered by privilege):
          - "public"        - no authentication required
          - "authenticated" - any logged-in user
          - "staff"         - elevated privileges
          - "admin"         - full access, bypasses scopes

        Custom roles are supported - they're matched literally against `access` config.
        """
        return "authenticated"

    def get_tenant_id(self, user) -> Any | None:
        """Return the tenant identifier for this user (e.g., organization_id, school_id).

        Return None if the user has no tenant (e.g., superadmin).
        """
        return None

    def get_owner_id(self, user) -> Any | None:
        """Return the owner identifier for this user (typically user.pk or user.id).

        Used for scope="owner" models where each user only sees their own data.
        """
        return getattr(user, "pk", None) or getattr(user, "id", None)

    def get_permissions(self, user) -> set[str]:
        """Return the permissions of the user, such as {"INVOICE_READ", "INVOICE_WRITE"}.

        Use them as values of a model's access=: Model(Invoice, access={"write": "INVOICE_WRITE"}).
        The default is the role alone. This runs for every checked request: cache a slow directory.
        If it raises, access is denied.
        """
        return {self.get_role(user)}

    def get_user_identifier(self, user) -> str:
        """Return a display identifier for audit trail (e.g., username, email).

        Override to customize. Default tries common attributes.
        """
        for attr in ("username", "email", "name"):
            val = getattr(user, attr, None)
            if val:
                return str(val)
        return str(user)


# Access levels ordered by privilege
ROLE_HIERARCHY = ["public", "authenticated", "staff", "admin"]


# Operations that share a requirement: {"read": ...} covers list and read, {"write": ...} the three writes
_GROUP = {"list": "read", "create": "write", "update": "write", "delete": "write"}


def _required(access, operation: str):
    """The requirement of an operation: itself, then its group, then "*", then any logged-in user."""
    if not isinstance(access, dict):
        return access
    for key in (operation, _GROUP.get(operation), "*"):
        if key in access:
            return access[key]
    return "authenticated"


def _satisfied(required, held: set[str]) -> bool:
    if required is None or required is True or required == "public":
        return True
    if required is False:
        return "admin" in held
    if isinstance(required, str):
        if required in ROLE_HIERARCHY:
            level = ROLE_HIERARCHY.index(required)
            return any(p in ROLE_HIERARCHY and ROLE_HIERARCHY.index(p) >= level for p in held)
        return required in held or "admin" in held  # a permission of your own: an administrator holds them all
    return any(_satisfied(r, held) for r in required) if required else _satisfied("authenticated", held)


def check_access(
    user_role: str,
    required_access: str | list | dict | bool | None,
    operation: str,
    permissions: set[str] | None = None,
) -> bool:
    """Check if a user satisfies the access required for an operation.

    Args:
        user_role: The role of the current user ("public" if unauthenticated).
        required_access: What the model asks for. A role ("authenticated", "staff", "admin"), a permission
            of your own ("INVOICE_WRITE"), a list of those (any of them is enough), None / "public" / True
            for no restriction, False for administrators only, or a dict mapping an operation to one of
            those. In a dict an operation falls back to its group ("read" for list and read, "write" for
            create, update and delete), then to "*", then to "authenticated".
        operation: "list", "read", "create", "update", "delete", "export" or one of your own.
        permissions: What the auth backend says the user holds (the role is always counted too).

    "export" needs the access of "list" and, when the dict declares an "export" key, that one as well.

    """
    held = {user_role, *(permissions or ())}
    if operation == "export":
        if not _satisfied(_required(required_access, "list"), held):
            return False
        return not isinstance(required_access, dict) or "export" not in required_access or _satisfied(
            required_access["export"], held,
        )
    return _satisfied(_required(required_access, operation), held)


def get_scope_filter(
    user,
    auth_backend: AuthBackend,
    scope: str | None,
    tenant_field: str | None,
    owner_field: str | None,
    user_role: str,
) -> dict[str, Any] | None:
    """Compute the filter dict to apply for multi-tenancy/ownership.

    Returns None if no filtering is needed (admin or no scope).
    Returns a dict like {"ecole_id": 5} or {"enseignant_id": 12}.
    Scope "both" combines tenant AND owner filters (both must match).
    """
    if scope is None or user_role == "admin":
        return None

    filters = {}

    if scope in ("tenant", "both"):
        tenant_id = auth_backend.get_tenant_id(user)
        if tenant_id is not None and tenant_field:
            filters[tenant_field] = tenant_id

    if scope in ("owner", "both"):
        owner_id = auth_backend.get_owner_id(user)
        if owner_id is not None and owner_field:
            filters[owner_field] = owner_id

    return filters or None
