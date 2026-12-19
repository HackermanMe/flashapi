"""Fine-grained permissions: one per operation, groups, several values, export, and the ones of your backend."""

from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient
from flask import Flask

from flashapi import Model
from flashapi.fastapi import FlashAPI
from flashapi.features.auth import AuthBackend, check_access
from flashapi.flask import register_models


class TestAccessRules:
    def test_a_group_covers_its_operations(self):
        access = {"read": "staff", "write": "admin"}
        assert check_access("staff", access, "list") and check_access("staff", access, "read")
        assert not check_access("authenticated", access, "list")
        assert not check_access("staff", access, "create")
        assert all(check_access("admin", access, op) for op in ("create", "update", "delete"))

    def test_a_specific_operation_beats_its_group(self):
        access = {"read": "staff", "list": "public"}
        assert check_access("public", access, "list")
        assert not check_access("public", access, "read")

    def test_a_default_for_everything_else(self):
        access = {"*": "staff", "list": "public"}
        assert check_access("public", access, "list")
        assert not check_access("authenticated", access, "delete")
        assert check_access("staff", access, "delete")

    def test_a_missing_key_still_means_authenticated(self):
        assert check_access("authenticated", {"list": "public"}, "create")
        assert not check_access("public", {"list": "public"}, "create")

    def test_several_values_mean_any_of_them(self):
        access = {"write": ["admin", "INVOICE_WRITE"]}
        assert check_access("authenticated", access, "create", {"INVOICE_WRITE"})
        assert check_access("admin", access, "create")
        assert not check_access("authenticated", access, "create", {"INVOICE_READ"})

    def test_a_permission_comes_from_the_backend_not_the_role(self):
        access = {"update": "INVOICE_WRITE"}
        assert check_access("authenticated", access, "update", {"INVOICE_WRITE"})
        assert not check_access("staff", access, "update")
        assert check_access("admin", access, "update")  # an administrator holds every permission

    def test_a_high_permission_covers_a_built_in_role(self):
        assert check_access("authenticated", {"list": "staff"}, "list", {"staff"})

    def test_export_needs_read_access_and_then_its_own_permission(self):
        access = {"read": "authenticated", "export": "INVOICE_EXPORT"}
        assert not check_access("authenticated", access, "export")
        assert check_access("authenticated", access, "export", {"INVOICE_EXPORT"})
        assert not check_access("public", {"read": "staff", "export": "public"}, "export")

    def test_export_follows_read_when_it_is_not_declared(self):
        assert check_access("authenticated", {"read": "authenticated"}, "export")
        assert not check_access("public", {"read": "authenticated"}, "export")


@dataclass
class Invoice:
    label: str


class Auth(AuthBackend):
    """The permissions come from your own directory in real life."""

    DIRECTORY = {"ann": {"INVOICE_READ"}, "bea": {"INVOICE_READ", "INVOICE_WRITE", "INVOICE_EXPORT"}}

    def authenticate(self, request):
        return request.headers.get("x-user")

    def get_permissions(self, user):
        if user == "broken":
            raise RuntimeError("the directory is down")
        return self.DIRECTORY.get(user, set())


RULES = {
    "read": "INVOICE_READ", "create": "INVOICE_WRITE", "update": "INVOICE_WRITE",
    "delete": ["INVOICE_DELETE", "admin"], "export": "INVOICE_EXPORT",
}
ANN, BEA, BROKEN = {"x-user": "ann"}, {"x-user": "bea"}, {"x-user": "broken"}


@pytest.fixture(params=["fastapi", "flask"])
def call(request, tmp_path):
    models = [Model(Invoice, access=RULES)]
    options = {"database": str(tmp_path / "i.db"), "auth_backend": Auth()}
    if request.param == "flask":
        app = Flask(__name__)
        register_models(app, models, **options)
        client = app.test_client()
        return lambda method, url, headers=None, json=None: client.open(
            url, method=method.upper(), headers=headers, json=json,
        ).status_code
    client = TestClient(FlashAPI(models, **options).app)
    return lambda method, url, headers=None, json=None: client.request(
        method.upper(), url, headers=headers, json=json,
    ).status_code


def test_each_operation_has_its_own_permission(call):
    assert call("get", "/api/invoices", ANN) == 200
    assert call("post", "/api/invoices", ANN, {"label": "x"}) == 403
    assert call("post", "/api/invoices", BEA, {"label": "x"}) == 201
    assert call("delete", "/api/invoices/1", BEA) == 403
    assert call("get", "/api/invoices") == 401


def test_export_has_a_permission_of_its_own(call):
    assert call("get", "/api/invoices/export?format=csv", ANN) == 403
    assert call("get", "/api/invoices/export?format=csv", BEA) == 200


def test_a_backend_that_fails_denies_access(call):
    assert call("get", "/api/invoices", BROKEN) == 403
