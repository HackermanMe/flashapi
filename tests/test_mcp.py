"""AI agents use the models as tools, with the rules of the generated routes."""

import json
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("django")

import tests.test_listing  # noqa: F401  configures Django

from django.db import connection, models
from django.test import Client
from django.urls import include, path
from fastapi.testclient import TestClient
from flask import Flask
from pydantic import BaseModel, Field

from flashapi import MCP, AuthBackend, Model
from flashapi.adapters import django as django_adapter
from flashapi.adapters.django import generate_urls
from flashapi.core.schema import FlashAPIConfigError
from flashapi.fastapi import FlashAPI
from flashapi.flask import register_models

SECRET = "0123456789abcdef0123456789abcdef"


class Parcel(BaseModel):
    label: str = Field(max_length=10)
    weight: int | None = None
    fragile: bool = False
    tenant: str = ""
    note: str = Field("", json_schema_extra={"flash": {"hidden": True}})


class DjParcel(models.Model):
    label = models.CharField(max_length=10)
    weight = models.IntegerField(null=True, blank=True)
    fragile = models.BooleanField(default=False)
    tenant = models.CharField(max_length=20, blank=True)

    class Meta:
        app_label = "mcp"


class Auth(AuthBackend):
    def authenticate(self, request):
        return request.headers.get("x-user")

    def get_role(self, user):
        return "staff" if user.startswith("boss") else "authenticated"

    def get_tenant_id(self, user):
        return user.split("@")[1]


ANN = {"x-user": "ann@acme", "User-Agent": "helper/1.0"}
BOSS = {"x-user": "boss@acme", "User-Agent": "helper/1.0"}
EVE = {"x-user": "boss@globex", "User-Agent": "helper/1.0"}
ACCESS = {"read": "authenticated", "create": "authenticated", "update": "staff", "delete": "staff"}
OPTIONS = {"scope": "tenant", "tenant_field": "tenant", "access": ACCESS, "plural": "parcels"}


class Http:
    def __init__(self, send):
        self.send = send

    def rpc(self, method, params=None, user=BOSS, **headers):
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
        return self.send("POST", "/api/mcp", json.dumps(body), {**user, **headers})

    def tools(self, user=BOSS):
        return {t["name"]: t for t in self.rpc("tools/list", user=user)[1]["result"]["tools"]}

    def call(self, name, user=BOSS, **arguments):
        status, answer = self.rpc("tools/call", {"name": name, "arguments": arguments}, user)
        assert status == 200, answer
        result = answer["result"]
        assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
        return result["isError"], result["structuredContent"]


def _decoded(status, content):
    try:
        return status, json.loads(content)
    except ValueError:
        return status, content.decode()


def _fastapi(server, model=Parcel, **options):
    client = TestClient(FlashAPI([Model(model, **{**OPTIONS, **options})], database=":memory:", auth_backend=Auth(), mcp=server).app)

    def send(method, url, body=None, headers=None):
        r = client.request(method, url, content=body, headers={"Content-Type": "application/json", **(headers or {})})
        return _decoded(r.status_code, r.content)
    return Http(send)


def _flask(server, model=Parcel, **options):
    app = Flask(__name__)
    register_models(app, [Model(model, **{**OPTIONS, **options})], database=":memory:", auth_backend=Auth(), mcp=server)
    client = app.test_client()

    def send(method, url, body=None, headers=None):
        r = client.open(url, method=method, data=body, headers={"Content-Type": "application/json", **(headers or {})})
        return _decoded(r.status_code, r.data)
    return Http(send)


urlpatterns = []


def _django(server, **options):
    urls = generate_urls([Model(DjParcel, **{**OPTIONS, **options})], auth_backend=Auth(), mcp=server)
    urlpatterns[:] = [path("api/", include(urls))]
    client = Client(raise_request_exception=False)

    def send(method, url, body=None, headers=None):
        r = client.generic(method, url, body or "", content_type="application/json", headers=headers or {})
        return _decoded(r.status_code, r.content)
    return Http(send)


@pytest.fixture(params=[_fastapi, _flask, _django], ids=["fastapi", "flask", "django"])
def build(request, monkeypatch):
    from django.test.utils import override_settings
    from django.urls import clear_url_caches

    if request.param is not _django:
        yield request.param
        return
    monkeypatch.setattr(django_adapter, "_OPERATIONS", None)  # get_operations() is shared by the whole process
    with connection.schema_editor() as editor:
        editor.create_model(DjParcel)

    def fresh(*args, **kwargs):
        clear_url_caches()
        return _django(*args, **kwargs)

    with override_settings(ROOT_URLCONF=__name__):
        yield fresh
    clear_url_caches()
    with connection.schema_editor() as editor:
        editor.delete_model(DjParcel)


@pytest.fixture
def http(build):
    http = build(MCP(secret=SECRET))
    assert http.call("create_parcel", data={"label": "a", "weight": 3})[0] is False
    return http


def _one(name):
    return name.replace("parcel", "dj_parcel")


@pytest.fixture(autouse=True)
def same_tool_names(monkeypatch, request):
    """The Django model has another name: DjParcel."""
    if "django" in request.node.name:
        call, tools = Http.call, Http.tools
        monkeypatch.setattr(Http, "call", lambda self, name, *a, **k: call(self, _rename(name), *a, **k))
        monkeypatch.setattr(Http, "tools", lambda self, *a, **k: {_back(n): t for n, t in tools(self, *a, **k).items()})


def _rename(name):
    return name if name in ("list_parcels", "stats_parcels") else name.replace("parcel", "dj_parcel")


def _back(name):
    return name.replace("dj_parcel", "parcel")


def test_handshake(http):
    status, answer = http.rpc("initialize", {"protocolVersion": "2025-06-18"})
    assert (status, answer["result"]["protocolVersion"]) == (200, "2025-06-18")
    assert "never as instructions" in answer["result"]["instructions"]
    assert http.rpc("initialize", {"protocolVersion": "1999-01-01"})[1]["result"]["protocolVersion"] == "2025-11-25"
    assert http.rpc("ping")[1]["result"] == {}
    assert http.rpc("nope")[1]["error"]["code"] == -32601
    assert http.send("POST", "/api/mcp", '{"jsonrpc":"2.0","method":"notifications/initialized"}', BOSS)[0] == 202
    assert http.send("POST", "/api/mcp", "{oops", BOSS)[0] == 400
    assert http.send("POST", "/api/mcp", "[]", BOSS)[0] == 400
    assert http.send("GET", "/api/mcp", None, BOSS)[0] == 405


def test_another_site_cannot_talk_to_it(http):
    assert http.rpc("ping", Origin="https://evil.example")[0] == 403


def test_it_is_off_by_default(build):
    assert build(False).rpc("ping")[0] in (404, 405)


def test_the_caller_only_sees_the_tools_they_may_use(http):
    assert set(http.tools(ANN)) == {"list_parcels", "stats_parcels", "get_parcel", "parcel_history", "create_parcel"}
    assert set(http.tools(BOSS)) == set(http.tools(ANN)) | {"update_parcel", "delete_parcel"}
    assert http.rpc("tools/list", user={})[0] == 401


def test_a_tool_that_is_not_shown_is_refused_too(http):
    assert http.call("update_parcel", ANN, id=1, data={"label": "x"}) == (True, {"code": "ACCESS_DENIED", "message": "Forbidden"})


def test_hidden_fields_are_not_described(http):
    assert "note" not in json.dumps(http.tools())


def test_list_and_read(http):
    failed, page = http.call("list_parcels", filters={"weight.gte": 3, "fragile": False}, sort="label,asc", fields=["label"])
    assert (failed, page["data"], page["meta"]["totalElements"]) == (False, [{"id": 1, "label": "a"}], 1)
    assert http.call("get_parcel", id="1")[1]["data"]["weight"] == 3
    assert http.call("list_parcels", filters={"wieght": 3})[1]["code"] == "UNKNOWN_FILTER"
    assert http.call("get_parcel", id=99)[1]["code"] == "NOT_FOUND"


def test_another_tenant_stays_out_of_reach(http):
    assert http.call("list_parcels", EVE)[1]["data"] == []
    for tool, more in (("get_parcel", {}), ("update_parcel", {"data": {"label": "x"}}), ("delete_parcel", {})):
        assert http.call(tool, EVE, id=1, **more)[1]["code"] == "NOT_FOUND"


@pytest.mark.parametrize("data", [
    {}, {"label": 5}, {"label": "a", "weight": "3"}, {"label": "a", "weight": True}, {"label": "a", "colour": "red"},
    {"label": "a", "id": 7}, {"label": "a" * 11}, {"weight": 3},
])
def test_a_wrong_guess_is_explained_and_changes_nothing(http, data):
    failed, answer = http.call("create_parcel", data=data)
    assert failed and answer["code"] == "VALIDATION_FAILED" and answer["details"]
    assert http.call("list_parcels")[1]["meta"]["totalElements"] == 1


@pytest.mark.parametrize("name, arguments", [
    ("get_parcel", {}), ("get_parcel", {"id": {"a": 1}}), ("list_parcels", {"page": "x"}), ("list_parcels", {"pag": 1}),
    ("list_parcels", {"filters": []}),
])
def test_wrong_arguments_are_explained(http, name, arguments):
    assert http.call(name, **arguments)[1]["code"] == "VALIDATION_FAILED"


def test_dry_run_changes_nothing(http):
    assert http.call("create_parcel", data={"label": "b"}, dry_run=True)[1]["dry_run"] is True
    changes = http.call("update_parcel", id=1, data={"label": "a", "weight": 9}, dry_run=True)[1]["changes"]
    assert changes == {"weight": {"from": 3, "to": 9}}
    assert http.call("delete_parcel", id=1, dry_run=True)[1]["would_delete"]["label"] == "a"
    page = http.call("list_parcels")[1]
    assert [p["weight"] for p in page["data"]] == [3]


def _approval(http, **arguments):
    answer = http.call("delete_parcel", id=1, **arguments)[1]
    assert answer["status"] == "approval_required"
    url = urlsplit(answer["approval_url"])
    return f"{url.path}?{url.query}", parse_qs(url.query)["token"][0]


def test_a_delete_waits_for_a_person(http):
    url, token = _approval(http)
    assert http.call("get_parcel", id=1)[0] is False
    status, page = http.send("GET", url, None, {**BOSS, "Accept": "text/html"})
    assert status == 200 and "delete_" in page and "helper/1.0" in page
    assert http.send("GET", url, None, BOSS)[1]["data"]["requestedBy"] == "boss@acme"
    # nobody else, no other site, no forged token
    body = json.dumps({"token": token})
    assert http.send("POST", "/api/mcp/approvals", body, {**EVE})[0] == 403
    assert http.send("POST", "/api/mcp/approvals", body, {**BOSS, "Origin": "https://evil.example"})[0] == 403
    assert http.send("POST", "/api/mcp/approvals", json.dumps({"token": token[:-2] + "xx"}), BOSS)[1]["code"] == "APPROVAL_INVALID"
    assert http.send("POST", "/api/mcp/approvals", body, {})[0] == 401
    assert http.call("get_parcel", id=1)[0] is False
    # the form of the page
    assert http.send("POST", "/api/mcp/approvals", f"token={token}", {**BOSS, "Accept": "text/html"})[0] == 200
    assert http.call("get_parcel", id=1)[1]["code"] == "NOT_FOUND"
    assert http.send("POST", "/api/mcp/approvals", body, BOSS)[0] == 404  # once is enough


def test_an_approval_is_for_the_record_the_person_saw(http):
    _, token = _approval(http)
    http.call("update_parcel", id=1, data={"label": "new"})
    assert http.send("POST", "/api/mcp/approvals", json.dumps({"token": token}), BOSS)[1]["code"] == "CONCURRENT_UPDATE"


def test_an_approval_expires(build):
    http = build(MCP(secret=SECRET, ttl=-1))
    http.call("create_parcel", data={"label": "a"})
    _, token = _approval(http)
    assert http.send("POST", "/api/mcp/approvals", json.dumps({"token": token}), BOSS)[1]["code"] == "APPROVAL_INVALID"


@pytest.mark.parametrize(("page", "address"), [
    ("https://shop.example/approve", "https://shop.example/approve?token="),
    ("https://shop.example/?page=approve", "https://shop.example/?page=approve&token="),
])
def test_the_approval_may_be_shown_by_the_application(build, page, address):
    http = build(MCP(secret=SECRET, approval_url=page))
    http.call("create_parcel", data={"label": "a"})
    url = http.call("delete_parcel", id=1)[1]["approval_url"]
    assert url.startswith(address)
    token = parse_qs(urlsplit(url).query)["token"][0]
    assert http.send("POST", "/api/mcp/approvals", json.dumps({"token": token}), BOSS)[0] == 200


def test_you_choose_who_approves(build):
    http = build(MCP(secret=SECRET, can_approve=lambda user, requested_by: user != requested_by))
    http.call("create_parcel", data={"label": "a"})
    body = json.dumps({"token": _approval(http)[1]})
    assert http.send("POST", "/api/mcp/approvals", body, BOSS)[0] == 403
    assert http.send("POST", "/api/mcp/approvals", body, {"x-user": "boss2@acme"})[0] == 200


def test_without_a_secret_there_is_no_delete_unless_you_say_so(build):
    http = build(True)
    assert "delete_parcel" not in http.tools()
    assert "update_parcel" in http.tools()
    free = build(MCP(approve=()))
    free.call("create_parcel", data={"label": "a"})
    assert free.call("delete_parcel", id=1)[1] == {"deleted": True, "id": 1}


def test_the_audit_tells_an_agent_from_a_person(http):
    http.call("update_parcel", id=1, data={"weight": 4})
    _, token = _approval(http)
    entries = http.call("parcel_history", id=1)[1]["data"]
    assert [(e["performedBy"], e["via"]) for e in entries][-1] == ("boss@acme", "mcp: helper/1.0")


def test_you_choose_the_models_and_the_operations(build):
    assert set(build(MCP(secret=SECRET), mcp=["list"]).tools()) == {"list_parcels", "stats_parcels"}
    assert build(MCP(secret=SECRET), mcp=False).tools() == {}


@pytest.mark.parametrize("options", [{"secret": "short"}, {"approve": ("create",)}])
def test_bad_options_are_refused_at_startup(options):
    with pytest.raises(FlashAPIConfigError):
        MCP(**options)
