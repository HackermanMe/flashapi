"""Model(cache=True): GETs are served from the cache, writes empty it, access rules still apply."""

import sqlite3
from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient
from flask import Flask

from flashapi import Model
from flashapi.fastapi import FlashAPI
from flashapi.features.auth import AuthBackend
from flashapi.flask import register_models


@dataclass
class Gadget:
    name: str
    tenant: str = ""


class Auth(AuthBackend):
    def authenticate(self, request):
        return request.headers.get("x-user")

    def get_role(self, user):
        return "authenticated"

    def get_tenant_id(self, user):
        return user.split("@")[1]


A = {"x-user": "ann@acme"}
B = {"x-user": "bob@globex"}


def build(framework, database, **options):
    model = Model(Gadget, access="authenticated", scope="tenant", tenant_field="tenant", **options)
    if framework == "flask":
        app = Flask(__name__)
        register_models(app, [model], database=database, auth_backend=Auth())
        client = app.test_client()
        return lambda method, url, headers=A, json=None: _json(
            client.open(url, method=method, headers=headers, json=json).get_json(silent=True)
        )
    client = TestClient(FlashAPI([model], database=database, auth_backend=Auth()).app)
    return lambda method, url, headers=A, json=None: _json(
        _body(client.request(method, url, headers=headers, json=json))
    )


def _body(response):
    return response.json() if response.content else None


def _json(body):
    return body.get("data") if body else None


def rename_behind_the_back_of_the_api(database, name):
    with sqlite3.connect(database) as conn:
        conn.execute("UPDATE gadgets SET name = ?", (name,))


@pytest.mark.parametrize("framework", ["fastapi", "flask"])
def test_reads_are_cached_until_a_write(framework, tmp_path):
    database = str(tmp_path / "g.db")
    api = build(framework, database, cache=True)
    api("POST", "/api/gadgets", json={"name": "first"})
    assert api("GET", "/api/gadgets")[0]["name"] == "first"
    assert api("GET", "/api/gadgets/1")["name"] == "first"

    rename_behind_the_back_of_the_api(database, "direct")
    assert api("GET", "/api/gadgets")[0]["name"] == "first"
    assert api("GET", "/api/gadgets/1")["name"] == "first"
    assert api("GET", "/api/gadgets", B) == []  # cached records are still filtered per user

    api("PUT", "/api/gadgets/1", json={"name": "second"})
    assert api("GET", "/api/gadgets")[0]["name"] == "second"
    assert api("GET", "/api/gadgets/1")["name"] == "second"

    api("DELETE", "/api/gadgets/bulk", json=[1])
    assert api("GET", "/api/gadgets") == []


@pytest.mark.parametrize("framework", ["fastapi", "flask"])
def test_there_is_no_cache_by_default(framework, tmp_path):
    database = str(tmp_path / "g.db")
    api = build(framework, database)
    api("POST", "/api/gadgets", json={"name": "first"})
    api("GET", "/api/gadgets/1")
    rename_behind_the_back_of_the_api(database, "direct")
    assert api("GET", "/api/gadgets/1")["name"] == "direct"
