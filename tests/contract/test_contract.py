"""The cases shared with the Java server and the TypeScript client, on the three frameworks."""

import json
import re
from pathlib import Path
from urllib.parse import urlencode

import pytest

pytest.importorskip("django")

import tests.test_listing  # noqa: F401  configures Django

import sqlalchemy as sa
from django.db import connection, models
from django.test import Client
from django.test.utils import override_settings
from django.urls import clear_url_caches, include, path
from fastapi.testclient import TestClient
from flask import Flask
from pydantic import BaseModel
from sqlalchemy.orm import declarative_base
from sqlalchemy.pool import StaticPool

from flashapi import MCP
from flashapi.adapters import django as django_adapter
from flashapi.adapters.django import generate_urls
from flashapi.fastapi import FlashAPI
from flashapi.flask import register_models

CASES = json.loads((Path(__file__).parent / "cases.json").read_text(encoding="utf-8"))
SERVER = MCP(secret="0123456789abcdef0123456789abcdef")
Base = declarative_base()
urlpatterns = []


def _pydantic():
    class Gadget(BaseModel):
        name: str
        price: float | None = None
        stock: int | None = None
        active: bool | None = None
        note: str | None = None
    return Gadget


class SaGadget(Base):
    __tablename__ = "gadgets"
    id = sa.Column(sa.Integer, primary_key=True)
    name = sa.Column(sa.String(50), nullable=False)
    price = sa.Column(sa.Float)
    stock = sa.Column(sa.Integer)
    active = sa.Column(sa.Boolean)
    note = sa.Column(sa.Text)


SaGadget.__name__ = "Gadget"


class Gadget(models.Model):
    name = models.CharField(max_length=50)
    price = models.FloatField(null=True)
    stock = models.IntegerField(null=True)
    active = models.BooleanField(null=True)
    note = models.TextField(null=True)

    class Meta:
        app_label = "contract"


def _body(content: bytes):
    if not content:
        return None
    text = content.decode("utf-8-sig")
    return json.loads(text) if text.startswith("{") else text


def _fastapi():
    client = TestClient(FlashAPI([_pydantic()], database=":memory:", mcp=SERVER).app)

    def send(method, url, body=None):
        r = client.request(method, url, content=body, headers={"Content-Type": "application/json"})
        return r.status_code, _body(r.content)
    yield send


def _flask():
    engine = sa.create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    app = Flask(__name__)
    register_models(app, [SaGadget], engine=engine, mcp=SERVER)

    def send(method, url, body=None):
        r = app.test_client().open(url, method=method, data=body, headers={"Content-Type": "application/json"})
        return r.status_code, _body(r.data)
    yield send


def _django():
    previous = django_adapter._OPERATIONS  # get_operations() is shared by the whole process
    with connection.schema_editor() as editor:
        editor.create_model(Gadget)
    clear_url_caches()
    urlpatterns[:] = [path("api/", include(generate_urls([Gadget], mcp=SERVER)))]

    def send(method, url, body=None):
        address, _, query = url.partition("?")
        if not address.endswith(("/mcp", ".json")):
            address += "/"
        r = Client(raise_request_exception=False).generic(
            method, address + ("?" + query if query else ""), body or "", content_type="application/json")
        return r.status_code, _body(r.content)
    with override_settings(ROOT_URLCONF=__name__):
        yield send
    clear_url_caches()
    django_adapter._OPERATIONS = previous
    with connection.schema_editor() as editor:
        editor.delete_model(Gadget)


@pytest.fixture(scope="module", params=[_fastapi, _flask, _django], ids=["fastapi", "flask", "django"])
def server(request):
    opened = request.param()
    send = next(opened)
    send.ids = {}
    send.openapi = "/openapi.json" if request.param is _fastapi else "/api/openapi.json"
    for record in CASES["records"]:
        status, created = send("POST", "/api/gadgets", json.dumps(record))
        assert status == 201, created
        send.ids[record["name"]] = created["data"]["id"]
    yield send
    next(opened, None)


def _each(group):
    return pytest.mark.parametrize("case", CASES[group], ids=[c["title"] for c in CASES[group]])


@_each("lists")
def test_lists(server, case):
    status, answer = server("GET", "/api/gadgets?" + urlencode(case["query"]))
    assert status == 200, answer
    assert [r["name"] for r in answer["data"]] == case["names"]
    assert answer["meta"]["totalElements"] == case["total"]


@_each("refused")
def test_refused(server, case):
    address = "/api/gadgets" + (f"/{case['id']}" if "id" in case else "")
    status, answer = server("GET", f"{address}?{urlencode(case['query'])}")
    assert (status, answer["code"]) == (case["status"], case["code"])


@_each("exports")
def test_exports(server, case):
    """Servers may separate with a comma or a semicolon: the header tells which."""
    status, answer = server("GET", "/api/gadgets/export?" + urlencode(case["query"]))
    assert (status, [re.split("[,;]", line) for line in answer.splitlines()]) == (200, case["rows"])


@_each("refusedExports")
def test_refused_exports(server, case):
    status, answer = server("GET", "/api/gadgets/export?" + urlencode(case["query"]))
    assert (status, answer["code"]) == (case["status"], case["code"])


@_each("stats")
def test_stats(server, case):
    status, answer = server("GET", "/api/gadgets/stats?" + urlencode(case["query"]))
    assert status == 200, answer
    assert answer == {"data": case["data"], "meta": {"total": case["total"], "truncated": case["truncated"]}}


@_each("refusedStats")
def test_refused_stats(server, case):
    status, answer = server("GET", "/api/gadgets/stats?" + urlencode(case["query"]))
    assert (status, answer["code"]) == (case["status"], case["code"])


def _rpc(server, method, params):
    status, answer = server("POST", "/api/mcp", json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}))
    assert status == 200, answer
    return answer["result"]


@_each("tools")
def test_tools(server, case):
    arguments = dict(case["arguments"])
    if str(arguments.get("id", "")).startswith("$"):
        arguments["id"] = server.ids[arguments["id"][1:]]
    result = _rpc(server, "tools/call", {"name": case["name"], "arguments": arguments})
    assert result["isError"] == case["isError"], result
    assert {k: result["structuredContent"].get(k) for k in case["answer"]} == case["answer"]


def test_history_starts_with_the_latest(server):
    created = server("POST", "/api/gadgets", json.dumps({"name": "Stool"}))[1]["data"]["id"]
    server("PUT", f"/api/gadgets/{created}", json.dumps({"stock": 1}))
    status, answer = server("GET", f"/api/gadgets/{created}/history")
    server("DELETE", f"/api/gadgets/{created}")
    assert (status, [e["action"] for e in answer["data"]]) == (200, CASES["historyAfterAnUpdate"])


def test_names_of_the_tools(server):
    assert sorted(t["name"] for t in _rpc(server, "tools/list", {})["tools"]) == CASES["toolNames"]


def test_description_for_the_interfaces(server):
    status, answer = server("GET", "/api/describe")
    expected = CASES["described"]
    [entity] = answer["data"]
    assert status == 200
    assert {k: entity[k] for k in ("path", "name", "key")} == {k: expected[k] for k in ("path", "name", "key")}
    assert entity["operations"][:5] == expected["operations"]
    assert [{k: f[k] for k in expected["fields"][0]} for f in entity["fields"]] == expected["fields"]


def test_description_for_the_generators(server):
    status, document = server("GET", server.openapi)
    assert status == 200
    entity = document["x-flashapi"]["entities"]["gadgets"]
    assert {k: entity[k] for k in CASES["entity"]} == CASES["entity"]
    assert sorted(document["components"]["schemas"]["Gadget"]["required"]) == CASES["entity"]["filters"]
    assert entity["create"] in document["components"]["schemas"]
