"""What the database refuses, what bulk routes report, and the hooks, on the three frameworks."""

import json

import pytest

pytest.importorskip("django")

import sqlalchemy as sa
from django.db import connection, models, transaction
from django.test import Client
from django.test.utils import override_settings
from django.urls import clear_url_caches, include, path
from fastapi.testclient import TestClient
from flask import Flask
from sqlalchemy.orm import declarative_base
from sqlalchemy.pool import StaticPool

import tests.test_listing  # noqa: F401  configures Django
from flashapi import FlashAPIError, Hooks, Model
from flashapi.adapters import django as django_adapter
from flashapi.adapters.django import generate_urls
from flashapi.core.problem import conflict
from flashapi.core.schema import FlashAPIConfigError
from flashapi.fastapi import FlashAPI
from flashapi.flask import register_models

Base = declarative_base()
urlpatterns = []


class SaTeam(Base):
    __tablename__ = "teams"
    id = sa.Column(sa.Integer, primary_key=True)
    code = sa.Column(sa.String(10), unique=True, nullable=False)
    label = sa.Column(sa.String(20))


class SaMember(Base):
    __tablename__ = "members"
    id = sa.Column(sa.Integer, primary_key=True)
    team_id = sa.Column(sa.Integer, sa.ForeignKey("teams.id"), nullable=False)


SaTeam.__name__, SaMember.__name__ = "Team", "Member"


class Team(models.Model):
    code = models.CharField(max_length=10, unique=True)
    label = models.CharField(max_length=20, null=True)

    class Meta:
        app_label = "writes"


class Member(models.Model):
    team = models.ForeignKey(Team, on_delete=models.PROTECT)

    class Meta:
        app_label = "writes"


def _engine():
    engine = sa.create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    sa.event.listen(engine, "connect", lambda c, _: c.execute("pragma foreign_keys=on"))
    Base.metadata.create_all(engine)
    return engine


class _Http:
    def __init__(self, send):
        self._send = send

    def __call__(self, method, url, body=None):
        status, content = self._send(method, url, json.dumps(body))
        return status, json.loads(content) if content else None


@pytest.fixture(params=["fastapi", "flask", "django"])
def build(request):
    """build(**options of FlashAPI) -> http(method, url, body) -> (status, answer)"""
    def entries(team, member, options):
        return [Model(team, plural="teams", **options.pop("team", {})), Model(member, plural="members")]

    def make(**options):
        if request.param == "fastapi":
            client = TestClient(FlashAPI(entries(SaTeam, SaMember, options), engine=_engine(), **options).app)

            def send(method, url, body):
                r = client.request(method, url, content=body, headers={"Content-Type": "application/json"})
                return r.status_code, r.content
        elif request.param == "flask":
            app = Flask(__name__)
            register_models(app, entries(SaTeam, SaMember, options), engine=_engine(), **options)

            def send(method, url, body):
                r = app.test_client().open(url, method=method, data=body, content_type="application/json")
                return r.status_code, r.data
        else:
            django_adapter._AUTO_PATTERNS = None
            urlpatterns[:] = [path("api/", include(generate_urls(entries(Team, Member, options), **options)))]
            clear_url_caches()

            def send(method, url, body):
                r = Client().generic(method, url + "/", body, content_type="application/json")
                return r.status_code, r.content
        http = _Http(send)
        http.checks_required = request.param != "fastapi"
        return http

    if request.param == "django":
        with connection.schema_editor() as editor:
            editor.create_model(Team)
            editor.create_model(Member)
        with override_settings(ROOT_URLCONF=__name__):
            yield make
        with connection.schema_editor() as editor:
            editor.delete_model(Member)
            editor.delete_model(Team)
    else:
        yield make


def test_the_database_refuses_with_a_code_and_not_with_a_500(build):
    http = build()
    first = http("POST", "/api/teams", {"code": "a"})[1]["data"]["id"]
    status, twice = http("POST", "/api/teams", {"code": "a"})
    assert (status, twice["code"], twice["details"][0]["field"]) == (409, "DUPLICATE_VALUE", "code")
    assert "UNIQUE" not in json.dumps(twice) and "teams." not in json.dumps(twice)
    second = http("POST", "/api/teams", {"code": "b"})[1]["data"]["id"]
    assert http("PUT", f"/api/teams/{second}", {"code": "a"})[1]["code"] == "DUPLICATE_VALUE"
    http("POST", "/api/members", {"team_id": first})
    status, used = http("DELETE", f"/api/teams/{first}")
    assert (status, used["code"]) == (409, "REFERENCE_CONFLICT")
    assert http("GET", f"/api/teams/{first}")[0] == 200


def test_a_bulk_request_says_what_was_refused(build):
    http = build()
    with transaction.atomic():  # Django with ATOMIC_REQUESTS: a refused item must not spoil the next ones
        status, answer = http("POST", "/api/teams/bulk", [{"code": "a"}, {"code": "a"}, {}, 3, {"code": "b"}])
    assert status == 201 and [t["code"] for t in answer["data"]] == ["a", "b"]
    assert answer["meta"] == {"total": 5, "succeeded": 2, "failed": 3}
    assert [(e["index"], e["code"]) for e in answer["errors"]] == [
        (1, "DUPLICATE_VALUE"), (2, "VALIDATION_FAILED"), (3, "INVALID_VALUE"),
    ]
    assert answer["errors"][1]["details"] == [{"field": "code", "message": "Field required"}]
    ids = [t["id"] for t in answer["data"]]
    changed = http("PUT", "/api/teams/bulk", [{"id": ids[0], "label": "x"}, {"label": "y"}, {"id": 999, "label": "z"}])[1]
    assert [(e["index"], e["code"]) for e in changed["errors"]] == [(1, "IDENTIFIER_REQUIRED"), (2, "NOT_FOUND")]
    gone = http("DELETE", "/api/teams/bulk", [*ids, 999])[1]
    assert gone["meta"]["succeeded"] == 2 and gone["errors"][0]["index"] == 2
    assert "errors" not in http("POST", "/api/teams/bulk", [{"code": "c"}])[1]


def test_bulk_routes_follow_the_permissions_of_the_model(build):
    http = build(team={"exclude": ["update", "delete"]})
    made = http("POST", "/api/teams/bulk", [{"code": "a"}])[1]["data"][0]["id"]
    assert http("DELETE", "/api/teams/bulk", [made])[0] == 405
    assert http("PUT", "/api/teams/bulk", [{"id": made, "code": "z"}])[0] == 405
    assert http("GET", f"/api/teams/{made}")[1]["data"]["code"] == "a"


def test_hooks_see_every_write(build):
    hooks, seen = Hooks(), []

    @hooks.before("create", "teams")
    @hooks.before("update", "Team")
    def upper(change):
        if "code" in change.data:
            change.data["code"] = change.data["code"].upper()
        elif change.record is None:
            change.data["code"] = "AUTO"  # a required field may come from here
        if change.data.get("label") == "no":
            raise FlashAPIError("VALIDATION_FAILED", "Not this one", details=[{"field": "label", "message": "Not this one"}])

    @hooks.before("delete", "teams")
    def keep(change):
        if change.record["code"] == "KEEP":
            raise FlashAPIError("ACCESS_DENIED", "This one stays")

    @hooks.after("create")
    @hooks.after("update")
    @hooks.after("delete")
    def note(change):
        seen.append((change.action, change.entity, change.record.get("code"), change.old and change.old["code"]))
        raise RuntimeError("the write is done, this is only logged")

    http = build(hooks=hooks)
    status, made = http("POST", "/api/teams", {"code": "keep"})
    assert (status, made["data"]["code"]) == (201, "KEEP")
    assert http("POST", "/api/teams/bulk", [{"code": "b"}])[1]["data"][0]["code"] == "B"
    if http.checks_required:  # FastAPI checks its own body first
        assert http("POST", "/api/teams", {"label": "x"})[1]["data"]["code"] == "AUTO"
        seen.pop()
    refused = http("POST", "/api/teams", {"code": "c", "label": "no"})
    assert (refused[0], refused[1]["details"][0]["field"]) == (400, "label")
    url = f"/api/teams/{made['data']['id']}"
    assert http("DELETE", url)[0] == 403
    assert http("PUT", url, {"code": "gone"})[1]["data"]["code"] == "GONE"
    assert http("DELETE", url)[0] == 204
    assert seen == [("create", "Team", "KEEP", None), ("create", "Team", "B", None),
                    ("update", "Team", "GONE", "KEEP"), ("delete", "Team", "GONE", None)]


def test_a_hook_for_nothing_is_refused_at_startup(build):
    hooks = Hooks()
    with pytest.raises(FlashAPIConfigError):
        hooks.before("save")
    with pytest.raises(FlashAPIConfigError):
        @hooks.after("create")
        async def later(change): ...
    hooks.after("create", "team")(lambda change: None)
    with pytest.raises(FlashAPIConfigError, match="not a model"):
        build(hooks=hooks)


@pytest.mark.parametrize(("driver", "code", "named"), [
    ({"sqlstate": "23505", "text": 'doublon\nDETAIL:  Key (code)=(a) already exists.'}, "DUPLICATE_VALUE", ["code"]),
    ({"pgcode": "23505", "text": 'Key (code, secret)=(a, b) already exists.'}, "DUPLICATE_VALUE", None),
    ({"sqlstate": "23503", "text": "viole la contrainte de clé étrangère"}, "REFERENCE_CONFLICT", None),
    ({"args": (1062, "Duplicate entry 'a' for key 'teams.code'")}, "DUPLICATE_VALUE", None),
    ({"args": (1451, "Cannot delete or update a parent row")}, "REFERENCE_CONFLICT", None),
    ({"sqlstate": "23514", "text": "check"}, "DATA_CONFLICT", None),
])
def test_each_database_is_understood(driver, code, named):
    cause = Exception(*driver.get("args", (driver.get("text"),)))
    for name in ("sqlstate", "pgcode"):
        if name in driver:
            setattr(cause, name, driver[name])
    error = type("IntegrityError", (Exception,), {})("x")
    error.orig = cause
    refused = conflict(error, {"code"})
    assert refused.code == code
    assert [d["field"] for d in refused.extra.get("details", [])] == (named or [])


def test_other_errors_are_not_conflicts():
    assert conflict(ValueError("unique"), {"code"}) is None
