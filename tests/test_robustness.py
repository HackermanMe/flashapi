"""Requests that used to crash, leak memory or answer with the wrong records."""

import hashlib
import hmac
import http.server
import threading

import pytest
from fastapi.testclient import TestClient
from flask import Flask
from pydantic import BaseModel

from flashapi.adapters.flask import register_models
from flashapi.fastapi import FlashAPI
from flashapi.features.rate_limit import RateLimiter
from flashapi.features.sorting import apply_sorting
from flashapi.features.webhooks import WebhookDispatcher
from flashapi.features.websocket import MAX_TOPICS, WebSocketHub, get_hub


class Product(BaseModel):
    name: str
    price: float
    note: str | None = None


@pytest.fixture
def client(tmp_path):
    return TestClient(FlashAPI(models=[Product], database=str(tmp_path / "t.db")).app, raise_server_exceptions=False)


@pytest.fixture(params=["fastapi", "flask"])
def any_client(request, tmp_path):
    database = str(tmp_path / "t.db")
    if request.param == "fastapi":
        return TestClient(FlashAPI(models=[Product], database=database).app)
    app = Flask(__name__)
    register_models(app, models=[Product], database=database)
    return app.test_client()


def test_export_applies_filters_search_and_sort(any_client):
    for name, price in (("beta", 200), ("alpha", 300), ("cheap", 1)):
        any_client.post("/api/products", json={"name": name, "price": price})

    lines = any_client.get("/api/products/export?format=csv&fields=name&price.gte=100&sort=name,asc").text.split()
    assert [line.lstrip("\ufeff") for line in lines] == ["name", "alpha", "beta"]
    lines = any_client.get("/api/products/export?format=csv&fields=name&search=cheap").text.split()
    assert lines[1:] == ["cheap"]


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_a_bulk_body_that_is_not_json_is_a_bad_request(client, method):
    response = client.request(method, "/api/products/bulk", content=b"{oops")
    assert response.status_code == 400
    assert response.json()["code"] == "MALFORMED_BODY"


@pytest.mark.parametrize("direction", ["asc", "desc"])
def test_sorting_on_an_empty_field_puts_it_last(client, direction):
    client.post("/api/products", json={"name": "a", "price": 1})
    client.post("/api/products", json={"name": "b", "price": 1, "note": "x"})
    response = client.get(f"/api/products?sort=note,{direction}")
    assert response.status_code == 200
    assert [p["name"] for p in response.json()["data"]] == ["b", "a"]


def test_sorting_keeps_zero_and_false():
    assert apply_sorting([{"n": 1}, {"n": None}, {"n": 0}], "n,asc", {"n"}) == [{"n": 0}, {"n": 1}, {"n": None}]


def test_a_strange_websocket_message_does_not_close_the_connection(client):
    with client.websocket_connect("/api/ws") as ws:
        for text in ("[]", "1", "null", '{"action":"subscribe","topic":{}}', "{oops"):
            ws.send_text(text)
        ws.send_json({"action": "subscribe", "topic": "/topic/product"})
        for _ in range(100):
            if get_hub().get_subscribers("Product"):
                break
            threading.Event().wait(0.02)
        assert get_hub().get_subscribers("Product")


def test_a_client_cannot_subscribe_without_limit():
    hub, connection = WebSocketHub(), object()
    for i in range(MAX_TOPICS + 50):
        hub.handle(f'{{"action":"subscribe","topic":"/topic/{i}"}}', connection)
    hub.handle('{"action":"subscribe","topic":"' + "x" * 1000 + '"}', connection)
    assert len(hub._subscribers) == MAX_TOPICS


def test_the_rate_limiter_forgets_old_addresses(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr("flashapi.features.rate_limit.time.time", lambda: now[0])
    limiter = RateLimiter(limit=2, window=60)
    for i in range(500):
        limiter.check(f"10.0.0.{i}")
    now[0] += 61
    limiter.check("someone")
    assert list(limiter._requests) == ["someone"]


@pytest.mark.parametrize("secret", ["s3cret", None])
def test_webhooks_are_signed_when_there_is_a_secret(secret):
    received, done = {}, threading.Event()

    class Receiver(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            received["body"] = self.rfile.read(int(self.headers["Content-Length"]))
            received["signature"] = self.headers.get("X-FlashAPI-Signature")
            self.send_response(204)
            self.end_headers()
            done.set()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Receiver)
    threading.Thread(target=server.handle_request, daemon=True).start()
    try:
        WebhookDispatcher([f"http://127.0.0.1:{server.server_port}"], secret=secret).dispatch("CREATE", "P", 1, {"a": 1})
        assert done.wait(10)
    finally:
        server.server_close()
    expected = secret and "sha256=" + hmac.new(secret.encode(), received["body"], hashlib.sha256).hexdigest()
    assert received["signature"] == expected
