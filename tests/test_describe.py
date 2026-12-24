"""What /describe tells each caller, the limits of the models, and the events that carry a path."""

import json
from enum import Enum
from typing import Literal

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field
from sqlalchemy.orm import declarative_base
from sqlalchemy.pool import StaticPool

from flashapi import Model
from flashapi.fastapi import FlashAPI
from flashapi.features.auth import AuthBackend

Base = declarative_base()


class Category(Base):
    __tablename__ = "categories"
    id = sa.Column(sa.Integer, primary_key=True)
    label = sa.Column(sa.String(20), nullable=False)


class Article(Base):
    __tablename__ = "articles"
    id = sa.Column(sa.Integer, primary_key=True)
    title = sa.Column(sa.String(20), nullable=False)
    body = sa.Column(sa.Text)
    status = sa.Column(sa.Enum("draft", "online"))
    category_id = sa.Column(sa.ForeignKey("categories.id"))
    author = sa.Column(sa.String(20))
    seen_at = sa.Column(sa.DateTime(timezone=True))
    read_at = sa.Column(sa.DateTime)
    secret = sa.Column(sa.String(20), info={"hidden": True})
    password = sa.Column(sa.String(20), info={"writeonly": True})


class Backend(AuthBackend):
    """The token is the name of the user, which is their role as well."""

    def authenticate(self, request):
        return request.headers.get("authorization", "").removeprefix("Bearer ") or None

    def get_role(self, user):
        return "admin" if user == "admin" else "staff" if user == "staff" else "authenticated"

    def get_owner_id(self, user):
        return user


@pytest.fixture
def client():
    engine = sa.create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    app = FlashAPI([
        Model(Category, access={"read": "staff", "write": "admin"}),
        Model(Article, access={"read": "public", "write": "authenticated", "delete": "admin"}, current_user_field="author"),
    ], engine=engine, auth_backend=Backend(), audit=False).app
    return TestClient(app)


def described(client, user=None) -> dict:
    reply = client.get("/api/describe", headers={"Authorization": f"Bearer {user}"} if user else {})
    assert reply.headers["cache-control"] == "no-store"
    return {entity["path"]: entity for entity in reply.json()["data"]}


def test_each_caller_sees_what_they_may_do(client):
    assert {path: e["operations"] for path, e in described(client).items()} == {
        "articles": ["list", "read", "export", "stats", "realtime"]}
    assert described(client, "ann")["articles"]["operations"] == [
        "list", "read", "create", "update", "export", "stats", "bulk", "realtime"]
    assert "delete" in described(client, "admin")["articles"]["operations"]
    assert list(described(client, "staff")) == ["categories", "articles"]


def test_a_relation_is_offered_to_whoever_may_choose_in_it(client):
    def category(user):
        return next(f for f in described(client, user)["articles"]["fields"] if f["name"] == "category_id")
    assert "relation" not in category("ann")
    assert category("staff")["relation"] == {"path": "categories", "key": "id", "expand": "category"}


def test_fields_say_what_an_interface_needs(client):
    fields = {f["name"]: f for f in described(client, "staff")["articles"]["fields"]}
    assert "secret" not in fields
    assert (fields["password"]["read"], fields["password"]["create"]) == (False, True)
    assert fields["body"]["multiline"] is True
    assert fields["status"]["enum"] == ["draft", "online"]
    assert fields["title"]["maxLength"] == 20
    assert fields["seen_at"]["zoned"] is True and "zoned" not in fields["read_at"]
    assert (fields["author"]["read"], fields["author"]["create"]) == (True, False)  # filled in by the server


def test_it_can_be_turned_off(tmp_path):
    client = TestClient(FlashAPI([Item], database=str(tmp_path / "a.db"), describe=False).app)
    assert client.get("/api/describe").status_code == 404


# -- the limits a model declares ----------------------------------------------


class Color(Enum):
    RED = "red"


class Item(BaseModel):
    name: str = Field(min_length=2, max_length=5, pattern="^[a-z]+$")
    price: float = Field(ge=0, lt=100, default=1)
    status: Literal["open", "closed"] = "open"
    color: Color = Color.RED
    level: Literal[1, 2] | None = None


@pytest.fixture
def items(tmp_path):
    return TestClient(FlashAPI([Item], database=str(tmp_path / "i.db")).app)


@pytest.mark.parametrize(("field", "value"), [
    ("name", "a"), ("name", "toolong"), ("name", "A1"), ("price", -1), ("price", 100),
    ("status", "lost"), ("color", "blue"), ("level", 3),
])
def test_a_value_out_of_the_limits_is_refused(items, field, value):
    for method, url in (("post", "/api/items"), ("put", "/api/items/1")):
        items.post("/api/items", json={"name": "ok"})
        reply = getattr(items, method)(url, json={"name": "abc", field: value})
        assert (reply.status_code, reply.json()["code"]) == (400, "VALIDATION_FAILED")
        assert [d["field"] for d in reply.json()["details"]] == [field]


def test_what_is_within_the_limits_goes_through(items):
    record = {"name": "abc", "price": 99.5, "status": "closed", "color": "red", "level": 2}
    reply = items.post("/api/items", json=record).json()["data"]
    assert {k: reply[k] for k in record} == record
    assert items.post("/api/items", json={"name": "abc"}).json()["data"]["color"] == "red"


def test_a_required_field_cannot_be_emptied(items):
    items.post("/api/items", json={"name": "abc"})
    assert items.put("/api/items/1", json={"name": None}).json()["code"] == "VALIDATION_FAILED"


# -- real-time events ---------------------------------------------------------


@pytest.mark.parametrize("topics", [["/topic/items"], ["/topic/item"], ["/topic/entities"], ["/topic/items", "/topic/item"]])
def test_an_event_reaches_the_topic_of_its_path_once(items, topics):
    with items.websocket_connect("/api/ws") as ws:
        for topic in topics:
            ws.send_text(json.dumps({"action": "subscribe", "topic": topic}))
        items.get("/api/items")  # the subscriptions are read before
        created = items.post("/api/items", json={"name": "abc"}).json()["data"]
        items.delete(f"/api/items/{created['id']}")
        first, second = json.loads(ws.receive_text()), json.loads(ws.receive_text())
    assert (first["type"], first["path"], first["entity"], first["data"]) == ("ENTITY_CREATED", "items", "Item", created)
    assert (second["type"], second["data"]["id"]) == ("ENTITY_DELETED", str(created["id"]))


def test_a_browser_gives_its_token_in_the_address(client):
    headers = {"Authorization": "Bearer admin"}
    with client.websocket_connect("/api/ws?token=staff") as ws, client.websocket_connect("/api/ws") as stranger:
        for socket in (ws, stranger):
            socket.send_text(json.dumps({"action": "subscribe", "topic": "/topic/entities"}))
        client.get("/api/articles")
        client.post("/api/categories", json={"label": "news"}, headers=headers)
        client.post("/api/articles", json={"title": "hello"}, headers=headers)
        assert json.loads(ws.receive_text())["path"] == "categories"
        assert json.loads(stranger.receive_text())["path"] == "articles"
