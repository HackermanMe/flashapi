"""Access rules must hold on every generated route, on every adapter."""

from dataclasses import dataclass, field

import pytest
from fastapi.testclient import TestClient
from flask import Flask
from starlette.websockets import WebSocketDisconnect

from flashapi import Model
from flashapi.core.schema import FlashAPIConfigError
from flashapi.fastapi import FlashAPI
from flashapi.features.auth import AuthBackend
from flashapi.features.export import export_csv
from flashapi.features.websocket import get_hub
from flashapi.flask import register_models


@dataclass
class School:
    name: str
    password: str = field(default="", metadata={"writeonly": True})
    tenant: str = ""


@dataclass
class Pupil:
    name: str
    school_id: int = 0
    tenant: str = ""


class Auth(AuthBackend):
    """The x-user header is "name@tenant"; root is an administrator."""

    def authenticate(self, request):
        return request.headers.get("x-user")

    def get_role(self, user):
        return "admin" if user.startswith("root@") else "authenticated"

    def get_tenant_id(self, user):
        return user.split("@")[1] or None


A = {"x-user": "ann@acme"}
B = {"x-user": "bob@globex"}
ROOT = {"x-user": "root@acme"}
NOWHERE = {"x-user": "eve@"}
RULES = {"access": "authenticated", "scope": "tenant", "tenant_field": "tenant", "soft_delete": False}


class Response:
    def __init__(self, status, body):
        self.status, self.body = status, body


class Client:
    def __init__(self, raw, flask):
        self.raw, self.flask = raw, flask

    def __call__(self, method, url, headers=None, json=None):
        if self.flask:
            r = self.raw.open(url, method=method.upper(), headers=headers, json=json)
            return Response(r.status_code, r.get_json(silent=True))
        r = self.raw.request(method.upper(), url, headers=headers, json=json)
        return Response(r.status_code, r.json() if r.content else None)


@pytest.fixture(params=["fastapi", "flask"])
def api(request, tmp_path):
    models = [Model(School, **RULES), Model(Pupil, **RULES)]
    database = str(tmp_path / "s.db")
    if request.param == "flask":
        app = Flask(__name__)
        register_models(app, models, database=database, auth_backend=Auth())
        client = Client(app.test_client(), True)
    else:
        client = Client(TestClient(FlashAPI(models, database=database, auth_backend=Auth()).app), False)
    created = client("post", "/api/schools", A, {"name": "Acme High", "password": "s3cret"})
    assert created.status == 201
    assert client("post", "/api/pupils", A, {"name": "Ann", "school_id": 1}).status == 201
    return client


def names(response):
    return [item["name"] for item in response.body["data"]]


def test_nested_route_requires_authentication(api):
    assert api("get", "/api/schools/1/pupils").status == 401


def test_nested_route_stays_in_the_tenant(api):
    assert api("get", "/api/schools/1/pupils", B).status == 404
    assert names(api("get", "/api/schools/1/pupils", A)) == ["Ann"]


def test_expand_shows_no_other_tenant_and_no_hidden_field(api):
    own = api("get", "/api/pupils?expand=school", A).body["data"][0]
    assert own["school"]["name"] == "Acme High"
    assert "password" not in own["school"]
    assert api("get", "/api/pupils/1?expand=school", A).body["data"]["school"]["name"] == "Acme High"
    api("post", "/api/pupils", B, {"name": "Spy", "school_id": 1})
    assert all("school" not in p for p in api("get", "/api/pupils?expand=school", B).body["data"])


def test_a_record_of_another_tenant_cannot_be_referenced(api):
    assert api("post", "/api/pupils", B, {"name": "Spy", "school_id": 1}).status == 400
    bulk = api("post", "/api/pupils/bulk", B, [{"name": "Spy", "school_id": 1}])
    assert bulk.body["meta"]["succeeded"] == 0


@pytest.mark.parametrize("query", ["search=s3cr", "password=s3cret", "password.startswith=s3"])
def test_hidden_fields_cannot_be_probed(api, query):
    api("post", "/api/schools", A, {"name": "Other", "password": "zzz"})
    answer = api("get", f"/api/schools?{query}", A)
    if query.startswith("search"):
        assert answer.body["data"] == []
    else:  # the same answer as for a field that does not exist
        assert (answer.status, answer.body["code"]) == (400, "UNKNOWN_FILTER")


def test_update_cannot_move_a_record_to_another_tenant(api):
    api("put", "/api/pupils/1", A, {"tenant": "globex", "name": "Anna"})
    api("put", "/api/pupils/bulk", A, [{"id": 1, "tenant": "globex"}])
    assert api("get", "/api/pupils/1", B).status == 404
    assert api("get", "/api/pupils/1", A).body["data"]["name"] == "Anna"


def test_admin_may_move_a_record(api):
    assert api("put", "/api/pupils/1", ROOT, {"tenant": "globex"}).status == 200
    assert api("get", "/api/pupils/1", B).status == 200


def test_history_stays_in_the_tenant(api):
    assert api("get", "/api/pupils/1/history", B).status == 404
    assert api("get", "/api/pupils/1/history", A).status == 200


def test_history_shows_no_hidden_field(api):
    api("put", "/api/schools/1", A, {"password": "n3w", "name": "New"})
    changes = api("get", "/api/schools/1/history", A).body["data"][-1]["changes"]
    assert "name" in changes and "password" not in changes


def test_a_user_without_tenant_sees_nothing(api):
    assert api("get", "/api/pupils", NOWHERE).status == 403
    assert api("get", "/api/pupils/1", NOWHERE).status == 403


def test_dashboard_metrics_are_for_administrators(api):
    assert api("get", "/api/dashboard/metrics.json").status == 401
    assert api("get", "/api/dashboard/metrics.json", A).status == 403
    assert api("get", "/api/dashboard/metrics.json", ROOT).status == 200


def test_bulk_requests_are_bounded(api):
    assert api("post", "/api/pupils/bulk", A, [{"name": "x"}] * 1001).status == 413


@pytest.mark.parametrize("framework", ["fastapi", "flask"])
def test_restore_stays_in_the_tenant(framework, tmp_path):
    @dataclass
    class Note:
        text: str
        tenant: str = ""

    rules = {**RULES, "soft_delete": True}
    database = str(tmp_path / "n.db")
    if framework == "flask":
        app = Flask(__name__)
        register_models(app, [Model(Note, **rules)], database=database, auth_backend=Auth())
        api = Client(app.test_client(), True)
    else:
        app = FlashAPI([Model(Note, **rules)], database=database, auth_backend=Auth()).app
        api = Client(TestClient(app), False)
    assert api("post", "/api/notes", A, {"text": "t"}).status == 201
    assert api("delete", "/api/notes/1", A).status == 204
    assert api("post", "/api/notes/1/restore", B).status == 404
    assert api("post", "/api/notes/1/restore", A).status == 204


def test_a_scoped_model_needs_an_auth_backend(tmp_path):
    with pytest.raises(FlashAPIConfigError):
        FlashAPI([Model(School, **RULES)], database=str(tmp_path / "x.db"))


class Socket:
    def __init__(self):
        self.received = []

    def send_message(self, message):
        self.received.append(message)


def test_events_of_a_protected_entity_skip_unknown_subscribers(tmp_path):
    app = Flask(__name__)
    register_models(app, [Model(School, **RULES)], database=str(tmp_path / "w.db"), auth_backend=Auth())
    api = Client(app.test_client(), True)
    anonymous, stranger, member = Socket(), Socket(), Socket()
    stranger.user, member.user = "bob@globex", "ann@acme"
    for conn in (anonymous, stranger, member):
        get_hub().subscribe("/topic/entities", conn)
    try:
        api("post", "/api/schools", A, {"name": "S", "password": "s3cret"})
    finally:
        for conn in (anonymous, stranger, member):
            get_hub().remove_connection(conn)
    assert anonymous.received == [] and stranger.received == []
    assert len(member.received) == 1 and "s3cret" not in member.received[0]


def test_websocket_of_another_origin_is_refused(tmp_path):
    api = FlashAPI([School], database=str(tmp_path / "o.db"))
    client = TestClient(api.app)
    with pytest.raises(WebSocketDisconnect), client.websocket_connect(
        "/api/ws", headers={"origin": "https://evil.example"}
    ):
        pass


def test_csv_export_neutralises_formulas():
    content = export_csv([{"name": "=HYPERLINK(1)", "n": -3}], ["name", "n"]).decode("utf-8-sig")
    assert "'=HYPERLINK(1)" in content and ";-3" in content


def test_an_authorised_subscriber_receives_events_over_a_real_websocket(tmp_path):
    api = FlashAPI([Model(School, **RULES)], database=str(tmp_path / "r.db"), auth_backend=Auth())
    client = TestClient(api.app)
    with client.websocket_connect("/api/ws", headers=A) as ws:
        ws.send_json({"action": "subscribe", "topic": "/topic/entities"})
        ws.send_json({"action": "ping"})  # handled after the subscription
        client.post("/api/schools", json={"name": "S", "password": "s3cret"}, headers=A)
        event = ws.receive_json()
    assert event["data"]["name"] == "S" and "password" not in event["data"]


def test_a_deleted_record_is_gone_with_sqlalchemy(tmp_path):
    sa = pytest.importorskip("sqlalchemy")
    from sqlalchemy.orm import declarative_base

    Base = declarative_base()

    class Card(Base):
        __tablename__ = "cards"
        id = sa.Column(sa.Integer, primary_key=True)
        label = sa.Column(sa.String)
        deleted_at = sa.Column(sa.DateTime, nullable=True)

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'c.db'}")
    Base.metadata.create_all(engine)
    client = TestClient(FlashAPI([Model(Card, soft_delete=True)], engine=engine).app)
    assert client.post("/api/cards", json={"label": "a"}).status_code == 201
    assert client.delete("/api/cards/1").status_code == 204
    assert client.get("/api/cards/1").status_code == 404
    assert client.put("/api/cards/1", json={"label": "b"}).status_code == 404
    assert client.post("/api/cards/1/restore").status_code == 204
    assert client.get("/api/cards/1").status_code == 200


class CookieAuth(Auth):
    def authenticate(self, request):
        cookie = request.headers.get("cookie", "")
        return cookie.removeprefix("session=") if cookie.startswith("session=") else None


@pytest.mark.parametrize("framework", ["fastapi", "flask"])
def test_another_site_cannot_write_with_the_cookie_of_a_user(framework, tmp_path):
    models = [Model(School, **RULES)]
    database = str(tmp_path / "f.db")
    if framework == "flask":
        app = Flask(__name__)
        register_models(app, models, database=database, auth_backend=CookieAuth(),
                        trusted_origins=["https://app.example"])
        api = Client(app.test_client(use_cookies=False), True)
    else:
        app = FlashAPI(models, database=database, auth_backend=CookieAuth(),
                       trusted_origins=["https://app.example"]).app
        api = Client(TestClient(app), False)
    cookie = {"cookie": "session=ann@acme"}
    evil = {**cookie, "origin": "https://evil.example"}
    assert api("post", "/api/schools", evil, {"name": "x"}).status == 403
    assert api("post", "/api/schools/bulk", evil, [{"name": "x"}]).status == 403
    assert api("get", "/api/schools", evil).status == 200  # reading stays with CORS
    assert api("post", "/api/schools", cookie, {"name": "x"}).status == 201
    trusted = {**cookie, "origin": "https://app.example"}
    assert api("post", "/api/schools", trusted, {"name": "y"}).status == 201
