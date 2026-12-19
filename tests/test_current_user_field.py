"""current_user_field: the caller is written on the record they create, whatever they send."""

from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient
from flask import Flask

from flashapi import Model
from flashapi.fastapi import FlashAPI
from flashapi.features.auth import AuthBackend
from flashapi.flask import register_models


@dataclass
class Post:
    title: str
    author_id: int = 0


class Auth(AuthBackend):
    def authenticate(self, request):
        return request.headers.get("x-user")

    def get_owner_id(self, user):
        return int(user)


@pytest.fixture(params=["fastapi", "flask"])
def post(request, tmp_path):
    options = {"database": str(tmp_path / "p.db"), "auth_backend": Auth()}
    models = [Model(Post, current_user_field="author_id", access={"create": "authenticated"})]
    if request.param == "flask":
        app = Flask(__name__)
        register_models(app, models, **options)
        client = app.test_client()
        return lambda body: client.post("/api/posts", json=body, headers={"x-user": "7"}).get_json()
    client = TestClient(FlashAPI(models, **options).app)
    return lambda body: client.post("/api/posts", json=body, headers={"x-user": "7"}).json()


def test_the_author_is_the_caller(post):
    assert post({"title": "hello"})["data"]["author_id"] == 7


def test_a_client_cannot_write_another_author(post):
    assert post({"title": "hello", "author_id": 99})["data"]["author_id"] == 7
