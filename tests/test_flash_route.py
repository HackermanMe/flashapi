"""A route of your own with the rules of a model: caller, permission, owner, hidden fields, error format."""

from dataclasses import dataclass, field

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from flask import Flask, g

from flashapi import Model
from flashapi.core.schema import FlashAPIConfigError
from flashapi.fastapi import FlashAPI
from flashapi.features.auth import AuthBackend
from flashapi.flask import register_models


@dataclass
class Order:
    label: str
    status: str = "NEW"
    secret: str = field(default="", metadata={"writeonly": True})
    tenant: str = ""


class Auth(AuthBackend):
    """x-user is "name@tenant"; names starting with stf are staff."""

    def authenticate(self, request):
        return request.headers.get("x-user")

    def get_role(self, user):
        return "staff" if user.startswith("stf") else "authenticated"

    def get_tenant_id(self, user):
        return user.split("@")[1]


ANN, BOB, STAFF = {"x-user": "ann@acme"}, {"x-user": "bob@globex"}, {"x-user": "stf@acme"}
RULES = {
    "access": {"list": "authenticated", "read": "authenticated", "update": "authenticated", "ship": "staff"},
    "scope": "tenant", "tenant_field": "tenant", "soft_delete": False,
}


class Reply:
    def __init__(self, status, body, content_type):
        self.status, self.body, self.type = status, body, content_type


@pytest.fixture(params=["fastapi", "flask"])
def shop(request, tmp_path):
    options = {"database": str(tmp_path / "s.db"), "auth_backend": Auth()}
    models = [Model(Order, **RULES)]
    if request.param == "flask":
        app = Flask(__name__)
        ops = register_models(app, models, **options)

        @app.post("/orders/<int:id>/ship")
        @ops.route(Order, "ship")
        def ship(id):
            return ops.update(Order, id, {}, user=g.flash_user, set={"status": "SHIPPED", "secret": "kept"})

        @app.get("/orders/mine")
        @ops.route(Order, "list")
        def mine():
            return ops.list(Order, user=g.flash_user)

        client = app.test_client()

        def send(method, url, headers=None):
            r = client.open(url, method=method.upper(), headers=headers)
            return Reply(r.status_code, r.get_json(silent=True), r.mimetype)
    else:
        flash = FlashAPI(models, **options)
        ops = flash.operations

        @flash.post("/orders/{id}/ship", entity=Order, operation="ship")
        async def ship(id: int, request: Request):
            return ops.update(Order, id, {}, user=request.state.flash_user, set={"status": "SHIPPED", "secret": "kept"})

        @flash.get("/orders/mine", entity=Order, operation="list")
        def mine(request: Request):
            return ops.list(Order, user=request.state.flash_user)

        client = TestClient(flash.app)

        def send(method, url, headers=None):
            r = client.request(method, url, headers=headers)
            return Reply(r.status_code, r.json() if r.content else None, r.headers.get("content-type", "").split(";")[0])
    ops.create(Order, {"label": "first", "status": "NEW", "secret": "hunter2"}, user=ANN["x-user"])
    return send, ops


def test_the_permission_of_the_operation_applies_even_if_it_is_not_generated(shop):
    send, _ = shop
    anonymous = send("post", "/orders/1/ship")
    assert (anonymous.status, anonymous.type, anonymous.body["code"]) == (401, "application/problem+json", "AUTHENTICATION_REQUIRED")
    forbidden = send("post", "/orders/1/ship", ANN)
    assert (forbidden.status, forbidden.body["code"]) == (403, "ACCESS_DENIED")
    assert send("post", "/orders/1/ship", STAFF).status == 200


def test_a_record_of_another_tenant_is_not_found(shop):
    send, ops = shop
    missing = send("post", "/orders/1/ship", {"x-user": "stf@globex"})
    assert (missing.status, missing.body["code"]) == (404, "NOT_FOUND")
    assert ops.find(Order, 1)["status"] == "NEW"


def test_the_method_writes_as_the_caller(shop):
    send, ops = shop
    send("post", "/orders/1/ship", STAFF)
    assert ops.find(Order, 1)["status"] == "SHIPPED"
    assert ops.history(Order, 1)[-1]["performedBy"] == "stf@acme"


def test_a_returned_record_hides_what_the_generated_routes_hide(shop):
    send, ops = shop
    shipped = send("post", "/orders/1/ship", STAFF).body
    record = shipped
    assert record["status"] == "SHIPPED" and "secret" not in record
    assert ops.find(Order, 1)["secret"] == "kept"  # the application itself sees everything


def test_a_returned_page_is_a_list_response_without_hidden_fields(shop):
    send, _ = shop
    body = send("get", "/orders/mine", ANN).body
    assert body["meta"]["totalElements"] == 1
    assert "secret" not in body["data"][0]
    assert send("get", "/orders/mine", BOB).body["data"] == []


def test_an_owner_scoped_route_that_cannot_check_the_owner_is_refused(tmp_path):
    @dataclass
    class Note:
        text: str
        owner_id: int = 0

    flash = FlashAPI(
        [Model(Note, access="authenticated", scope="owner", owner_field="owner_id")],
        database=str(tmp_path / "n.db"), auth_backend=Auth(),
    )
    with pytest.raises(FlashAPIConfigError):
        @flash.delete("/notes/purge", entity=Note, operation="delete")
        async def purge():
            pass
