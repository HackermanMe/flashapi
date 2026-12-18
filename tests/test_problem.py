"""Every error is a problem document (RFC 9457) with a stable code."""

from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient
from flask import Flask

from flashapi import Model
from flashapi.fastapi import FlashAPI
from flashapi.features.auth import AuthBackend
from flashapi.flask import register_models

PROBLEM = "application/problem+json"


@dataclass
class Book:
    title: str
    pages: int = 0


class Auth(AuthBackend):
    def authenticate(self, request):
        return request.headers.get("x-user")

    def get_role(self, user):
        return "authenticated"


class Reply:
    def __init__(self, status, body, content_type, headers):
        self.status, self.body, self.type, self.headers = status, body, content_type, headers


@pytest.fixture(params=["fastapi", "flask"])
def call(request, tmp_path):
    database = str(tmp_path / "b.db")
    options = {"database": database, "auth_backend": Auth()}
    if request.param == "flask":
        app = Flask(__name__)
        register_models(app, [Model(Book, access="authenticated")], rate_limit=50, **options)
        client = app.test_client()

        def send(method, url, **kwargs):
            r = client.open(url, method=method.upper(), **kwargs)
            return Reply(r.status_code, r.get_json(silent=True), r.mimetype, r.headers)
    else:
        client = TestClient(FlashAPI([Model(Book, access="authenticated")], rate_limit=50, **options).app)

        def send(method, url, **kwargs):
            r = client.request(method, url, **kwargs)
            body = r.json() if r.content else None
            return Reply(r.status_code, body, r.headers.get("content-type", "").split(";")[0], r.headers)
    return send


ANN = {"x-user": "ann"}


def test_a_missing_record_is_a_problem(call):
    r = call("get", "/api/books/99", headers={**ANN, "x-request-id": "req-7"})
    assert (r.status, r.type) == (404, PROBLEM)
    assert r.body["code"] == "NOT_FOUND"
    assert r.body["type"] == "about:blank"
    assert r.body["title"] == "Not Found"
    assert r.body["status"] == 404
    assert r.body["instance"] == "/api/books/99"
    assert r.body["correlationId"] == "req-7"
    assert r.body["error"] == r.body["detail"]  # kept for clients written before


def test_a_correlation_id_is_made_up_when_none_is_sent(call):
    assert call("get", "/api/books/99", headers=ANN).body["correlationId"]


def test_authentication_codes(call):
    assert call("get", "/api/books").body["code"] == "AUTHENTICATION_REQUIRED"


def test_a_body_that_is_not_a_list(call):
    r = call("post", "/api/books/bulk", headers=ANN, json={"title": "x"})
    assert (r.status, r.body["code"]) == (400, "LIST_EXPECTED")


def test_too_many_items(call):
    r = call("post", "/api/books/bulk", headers=ANN, json=[{"title": "x"}] * 1001)
    assert (r.status, r.body["code"]) == (413, "TOO_MANY_ITEMS")


def test_an_invalid_page_parameter(call):
    r = call("get", "/api/books?page=abc", headers=ANN)
    assert (r.status, r.type) == (400, PROBLEM)


def test_an_unsupported_export_format(call):
    r = call("get", "/api/books/export?format=exe", headers=ANN)
    assert (r.status, r.body["code"]) == (400, "FORMAT_UNAVAILABLE")


def test_a_refused_field_is_named(call):
    r = call("post", "/api/books", headers=ANN, json={"pages": 3})
    assert (r.status, r.type, r.body["code"]) == (400, PROBLEM, "VALIDATION_FAILED")
    assert r.body["details"][0]["field"] == "title"
    assert r.body["details"][0]["message"]


def test_an_unknown_route_under_the_api_is_a_problem(call):
    r = call("get", "/api/nothing/here", headers=ANN)
    assert (r.status, r.type, r.body["code"]) == (404, PROBLEM, "NOT_FOUND")


def test_the_rate_limit_is_a_problem():
    app = Flask(__name__)
    register_models(app, [Book], database=":memory:", rate_limit=1)
    client = app.test_client()
    client.get("/api/books")
    r = client.get("/api/books")
    assert (r.status_code, r.mimetype) == (429, PROBLEM)
    assert r.get_json()["code"] == "RATE_LIMITED"
    assert "retryAfter" in r.get_json()
