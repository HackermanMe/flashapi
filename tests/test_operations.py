"""FlashOperations: the generated behaviour, for the code of the application."""

import asyncio
from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient
from flask import Flask

from flashapi import FlashAPIError, Model
from flashapi.fastapi import FlashAPI
from flashapi.features import websocket
from flashapi.features.auth import AuthBackend
from flashapi.features.webhooks import WebhookDispatcher
from flashapi.flask import register_models


@dataclass
class Team:
    name: str
    tenant: str = ""


@dataclass
class Player:
    name: str
    team_id: int = 0
    tenant: str = ""
    badge: str = ""


class Auth(AuthBackend):
    def authenticate(self, request):
        return request.headers.get("x-user")

    def get_tenant_id(self, user):
        return user.split("@")[1]


ANN, BOB = "ann@acme", "bob@globex"
RULES = {"access": "authenticated", "scope": "tenant", "tenant_field": "tenant", "soft_delete": False}


@pytest.fixture(params=["fastapi", "flask"])
def world(request, tmp_path, monkeypatch):
    hooks, events = [], []
    monkeypatch.setattr(WebhookDispatcher, "dispatch", lambda self, *a: hooks.append(a[0]))
    monkeypatch.setattr(websocket, "broadcast_event", lambda entity, event, **kw: events.append(event))

    async def publish(entity, event, **kw):
        events.append(event)

    monkeypatch.setattr(websocket, "broadcast_event_async", publish)
    options = {
        "database": str(tmp_path / "o.db"), "auth_backend": Auth(), "webhook_urls": ["http://hooks.invalid"],
    }
    models = [Model(Team, **RULES), Model(Player, cache=True, **RULES)]
    if request.param == "flask":
        app = Flask(__name__)
        ops = register_models(app, models, **options)
        client = app.test_client()
        call = lambda method, url, user=ANN, json=None: client.open(  # noqa: E731
            url, method=method, headers={"x-user": user}, json=json,
        ).get_json(silent=True)
    else:
        flash = FlashAPI(models, **options)
        ops, client = flash.operations, TestClient(flash.app)
        call = lambda method, url, user=ANN, json=None: (  # noqa: E731
            lambda r: r.json() if r.content else None
        )(client.request(method, url, headers={"x-user": user}, json=json))
    return ops, call, hooks, events


def test_a_write_leaves_the_traces_of_a_route(world):
    ops, call, hooks, events = world
    team = ops.create(Team, {"name": "Reds"}, user=ANN)
    ops.update(Team, team["id"], {"name": "Blues"}, user=ANN)
    ops.delete(Team, team["id"], user=ANN)

    assert hooks == ["CREATE", "UPDATE", "DELETE"]
    assert len(events) == 3
    # the history of a hard-deleted record is for unrestricted callers
    history = ops.history(Team, team["id"])
    assert [entry["action"] for entry in history] == ["DELETE", "UPDATE", "CREATE"]
    assert history[-1]["performedBy"] == ANN
    assert history[1]["changes"]["name"] == {"from": "Reds", "to": "Blues"}


def test_the_scope_of_the_user_applies(world):
    ops, call, *_ = world
    team = ops.create(Team, {"name": "Reds", "tenant": "globex"}, user=ANN)
    assert team["tenant"] == "acme"  # a body cannot choose its tenant
    assert ops.find(Team, team["id"], user=BOB) is None
    assert ops.find(Team, team["id"], user=ANN)["name"] == "Reds"
    assert ops.list(Team, user=BOB).total == 0
    assert [t["name"] for t in ops.list(Team, user=ANN).items] == ["Reds"]
    with pytest.raises(FlashAPIError) as refused:
        ops.update(Team, team["id"], {"name": "Hacked"}, user=BOB)
    assert (refused.value.code, refused.value.status) == ("NOT_FOUND", 404)
    with pytest.raises(FlashAPIError):
        ops.delete(Team, team["id"], user=BOB)


def test_without_a_user_it_is_a_job_that_sees_everything(world):
    ops, *_ = world
    ops.create(Team, {"name": "A", "tenant": "acme"})
    ops.create(Team, {"name": "B", "tenant": "globex"})
    assert ops.list(Team).total == 2


def test_clients_cannot_set_what_only_the_application_may(world):
    ops, *_ = world
    player = ops.create(Player, {"name": "Ann", "nonsense": 1}, user=ANN, set={"badge": "gold"})
    assert player["badge"] == "gold" and "nonsense" not in player


def test_a_reference_outside_the_scope_is_refused(world):
    ops, *_ = world
    team = ops.create(Team, {"name": "Reds"}, user=ANN)
    with pytest.raises(FlashAPIError) as refused:
        ops.create(Player, {"name": "Spy", "team_id": team["id"]}, user=BOB)
    assert refused.value.code == "UNKNOWN_REFERENCE"


def test_a_missing_field_is_named(world):
    ops, *_ = world
    with pytest.raises(FlashAPIError) as refused:
        ops.create(Team, {}, user=ANN)
    assert refused.value.code == "VALIDATION_FAILED"
    assert refused.value.extra["details"][0]["field"] == "name"


def test_the_cache_of_the_routes_follows_the_operations(world):
    ops, call, *_ = world
    player = ops.create(Player, {"name": "Ann"}, user=ANN)
    assert call("get", f"/api/players/{player['id']}")["data"]["name"] == "Ann"
    ops.update(Player, player["id"], {"name": "Anna"}, user=ANN)
    assert call("get", f"/api/players/{player['id']}")["data"]["name"] == "Anna"


def test_the_routes_and_the_operations_leave_the_same_traces(world):
    ops, call, hooks, events = world
    call("post", "/api/teams", json={"name": "Via route"})
    by_route = (list(hooks), list(events))
    hooks.clear(), events.clear()
    ops.create(Team, {"name": "Via ops"}, user=ANN)
    assert (hooks, events) == by_route


def test_soft_delete_and_restore(tmp_path):
    @dataclass
    class Note:
        text: str

    app = Flask(__name__)
    ops = register_models(app, [Model(Note, soft_delete=True)], database=str(tmp_path / "n.db"))
    note = ops.create(Note, {"text": "t"})
    ops.delete(Note, note["id"])
    assert ops.find(Note, note["id"]) is None
    ops.restore(Note, note["id"])
    assert ops.find(Note, note["id"])["text"] == "t"
    with pytest.raises(FlashAPIError):
        ops.restore(Note, 999)


def test_an_error_leaving_a_fastapi_route_is_a_problem(tmp_path):
    flash = FlashAPI([Team], database=str(tmp_path / "e.db"))

    @flash.get("/boom")
    async def boom():
        flash.operations.update(Team, 99, {"name": "x"})

    reply = TestClient(flash.app).get("/boom")
    assert (reply.status_code, reply.headers["content-type"]) == (404, "application/problem+json")
    assert reply.json()["code"] == "NOT_FOUND"


def test_an_error_leaving_a_flask_route_is_a_problem(tmp_path):
    app = Flask(__name__)
    ops = register_models(app, [Team], database=str(tmp_path / "e.db"))

    @app.get("/boom")
    def boom():
        ops.update(Team, 99, {"name": "x"})

    reply = app.test_client().get("/boom")
    assert (reply.status_code, reply.mimetype, reply.get_json()["code"]) == (404, "application/problem+json", "NOT_FOUND")


def test_events_reach_subscribers_from_an_async_route(tmp_path, monkeypatch):
    seen = []

    async def publish(entity, event, **kw):
        seen.append(event)

    monkeypatch.setattr(websocket, "broadcast_event_async", publish)
    flash = FlashAPI([Team], database=str(tmp_path / "a.db"))

    @flash.post("/hire")
    async def hire():
        flash.operations.create(Team, {"name": "New"})
        await asyncio.sleep(0)
        return {"events": len(seen)}

    assert TestClient(flash.app).post("/hire").json() == {"events": 1}
