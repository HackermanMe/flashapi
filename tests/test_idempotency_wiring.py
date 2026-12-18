"""idempotency=True: a repeated write is executed once, and a key belongs to its sender."""

from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient
from flask import Flask

from flashapi.fastapi import FlashAPI
from flashapi.features.auth import AuthBackend
from flashapi.features.idempotency import InMemoryIdempotencyStore, SQLiteIdempotencyStore
from flashapi.flask import register_models


@dataclass
class Order:
    label: str


class Auth(AuthBackend):
    def authenticate(self, request):
        return request.headers.get("x-user")

    def get_role(self, user):
        return "authenticated"


KEY = "0f8fad5b-d9cb-469f-a165-70867728950e"


def build(framework, database, **options):
    if framework == "flask":
        app = Flask(__name__)
        register_models(app, [Order], database=database, auth_backend=Auth(), **options)
        client = app.test_client()

        def send(method, url, user="ann", key=KEY, **kwargs):
            headers = {"x-user": user, **({"Idempotency-Key": key} if key else {})}
            r = client.open(url, method=method, headers=headers, **kwargs)
            return r.status_code, r.get_json(silent=True), r.headers.get("Idempotency-Replay")
    else:
        client = TestClient(FlashAPI([Order], database=database, auth_backend=Auth(), **options).app)

        def send(method, url, user="ann", key=KEY, **kwargs):
            headers = {"x-user": user, **({"Idempotency-Key": key} if key else {})}
            r = client.request(method, url, headers=headers, **kwargs)
            return r.status_code, r.json() if r.content else None, r.headers.get("Idempotency-Replay")
    return send


def count(send):
    return len(send("GET", "/api/orders", key=None)[1]["data"])


@pytest.fixture(params=["fastapi", "flask"])
def framework(request):
    return request.param


@pytest.mark.parametrize("store", [InMemoryIdempotencyStore, SQLiteIdempotencyStore])
def test_a_repeated_write_is_executed_once(framework, store, tmp_path):
    send = build(framework, str(tmp_path / "o.db"), idempotency=store())
    first = send("POST", "/api/orders", json={"label": "a"})
    again = send("POST", "/api/orders", json={"label": "a"})
    assert first[0] == again[0] == 201
    assert again[1] == first[1]
    assert (first[2], again[2]) == (None, "true")
    assert count(send) == 1


def test_a_key_reused_for_another_request_is_refused(framework, tmp_path):
    send = build(framework, str(tmp_path / "o.db"), idempotency=True)
    send("POST", "/api/orders", json={"label": "a"})
    status, body, _ = send("POST", "/api/orders", json={"label": "b"})
    assert (status, body["code"]) == (422, "IDEMPOTENCY_CONFLICT")
    assert count(send) == 1


def test_a_key_belongs_to_its_sender(framework, tmp_path):
    send = build(framework, str(tmp_path / "o.db"), idempotency=True)
    send("POST", "/api/orders", json={"label": "secret"})
    status, body, replay = send("POST", "/api/orders", user="bob", json={"label": "mine"})
    assert (status, body["data"]["label"], replay) == (201, "mine", None)


def test_a_failed_request_can_be_sent_again(framework, tmp_path):
    send = build(framework, str(tmp_path / "o.db"), idempotency=True)
    assert send("PUT", "/api/orders/1", json={"label": "a"})[0] == 404
    send("POST", "/api/orders", key=None, json={"label": "x"})
    assert send("PUT", "/api/orders/1", json={"label": "a"})[0] == 200


def test_a_request_still_running_is_not_executed_twice(framework, tmp_path):
    class Busy(InMemoryIdempotencyStore):
        def release(self, key):
            pass

        def store(self, key, method, path, body_hash, status, body, headers):
            if status == 0:  # the reservation only: as if the first request had not answered yet
                super().store(key, method, path, body_hash, status, body, headers)

    send = build(framework, str(tmp_path / "o.db"), idempotency=Busy())
    send("POST", "/api/orders", json={"label": "a"})
    status, body, _ = send("POST", "/api/orders", json={"label": "a"})
    assert (status, body["code"]) == (409, "IDEMPOTENCY_IN_PROGRESS")
    assert count(send) == 1


def test_idempotency_is_off_by_default(framework, tmp_path):
    send = build(framework, str(tmp_path / "o.db"))
    send("POST", "/api/orders", json={"label": "a"})
    send("POST", "/api/orders", json={"label": "a"})
    assert count(send) == 2
