"""Figures made in SQL and figures made in Python must be the same, and never say more than the list."""

import datetime as dt
import enum
import itertools

import pytest

from tests.test_listing import FILTERS, fruits  # noqa: F401  a fixture, and it configures Django

import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field
from sqlalchemy.orm import declarative_base
from sqlalchemy.pool import StaticPool

from flashapi import AuthBackend, Model
from flashapi.core import stats
from flashapi.core.problem import FlashAPIError
from flashapi.fastapi import FlashAPI
from flashapi.storage.base import Storage

GROUPS = ["", "ok", "qty", "price", "name", "day", "day:month", "day:year"]
SORTS = ["", "count,asc", "group,desc", "sum:price,desc", "avg:qty,asc"]
METRICS = "sum:qty,avg:qty,min:price,max:price,sum:price"


def _rounded(answer):
    """The last digit of an average depends on who divides."""
    for row in answer["data"]:
        for function in stats.FUNCTIONS:
            row[function] = {k: v if v is None else round(v, 9) for k, v in row.get(function, {}).items()}
    return answer


@pytest.mark.parametrize("params", FILTERS, ids=str)
def test_sql_counts_like_python(fruits, params, monkeypatch):  # noqa: F811
    schema, storage = fruits
    monkeypatch.setattr(schema, "strict_filters", False)
    around = itertools.cycle(itertools.product((2, 50), [{}, {"team": "red"}]))  # 4 of them for 5 sorts: all meet
    for (group, sort), (size, scope) in zip(itertools.product(GROUPS, SORTS), around):
        if not group and sort.startswith("group"):
            continue
        plan = stats.plan(schema, {**params, "groupBy": group, "metrics": METRICS + ",avg:qty", "sort": sort,
                                   "size": size}, scope=scope)
        with_sql = _rounded(stats.stats(storage, schema, plan))
        with monkeypatch.context() as patch:
            patch.setattr(type(storage), "stats", Storage.stats)
            assert with_sql == _rounded(stats.stats(storage, schema, plan)), (group, sort, size, scope)


def test_the_latest_dates_in_the_order_of_time(fruits):  # noqa: F811
    schema, storage = fruits

    def groups(**params):
        answer = stats.stats(storage, schema, stats.plan(schema, params))
        return [(r["group"], r["count"]) for r in answer["data"]], answer["meta"]

    assert groups(groupBy="day:year") == (
        [("2023", 1), ("2024", 3), ("2025", 1), (None, 1)], {"total": 6, "truncated": False})
    assert groups(groupBy="day:month", size="2") == ([("2024-03", 1), ("2025-01", 1)], {"total": 6, "truncated": True})
    assert groups(groupBy="day", size="1", sort="group,asc")[0] == [("2023-12-31", 1)]


Base = declarative_base()


class State(enum.Enum):
    PAID = "paid"
    LATE = "late"


class SaInvoice(Base):
    __tablename__ = "sa_invoices"
    id = sa.Column(sa.Integer, primary_key=True)
    state = sa.Column(sa.Enum(State))
    total = sa.Column(sa.Numeric(10, 2))
    sent = sa.Column(sa.DateTime(timezone=True))
    customer_id = sa.Column(sa.Integer, sa.ForeignKey("sa_customers.id"))


class SaCustomer(Base):
    __tablename__ = "sa_customers"
    id = sa.Column(sa.Integer, primary_key=True)
    name = sa.Column(sa.String(50))


def test_choices_moments_and_relations():
    engine = sa.create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    api = TestClient(FlashAPI([SaInvoice, SaCustomer], engine=engine).app)
    customer = api.post("/api/sacustomers", json={"name": "Ann"}).json()["data"]["id"]
    for state, total, sent in (("paid", 10.25, "2026-01-31T23:30:00"), ("paid", 5, "2026-02-01T00:10:00"),
                               ("late", 100, "2026-02-14T08:00:00")):
        r = api.post("/api/sainvoices", json={"state": state, "total": total, "sent": sent, "customer_id": customer})
        assert r.status_code == 201, r.text

    def figures(query):
        r = api.get("/api/sainvoices/stats?" + query)
        assert r.status_code == 200, r.text
        return r.json()["data"]

    assert figures("groupBy=state&metrics=sum:total") == [
        {"group": "paid", "count": 2, "sum": {"total": 15.25}}, {"group": "late", "count": 1, "sum": {"total": 100}}]
    assert figures("groupBy=sent:month") == [{"group": "2026-01", "count": 1}, {"group": "2026-02", "count": 2}]
    assert figures("groupBy=customer_id") == [{"group": customer, "count": 3}]
    # the sum of a key says nothing
    assert api.get("/api/sainvoices/stats?metrics=sum:customer_id").json()["code"] == "INVALID_PARAMETER"
    assert api.get("/api/sainvoices/stats?metrics=max:id").json()["code"] == "INVALID_PARAMETER"


class Payslip(BaseModel):
    tenant: str = ""
    team: str
    hours: int = 0
    salary: float = Field(default=0, json_schema_extra={"flash": {"hidden": True}})
    pin: int = Field(default=0, json_schema_extra={"flash": {"writeonly": True}})


class Auth(AuthBackend):
    def authenticate(self, request):
        return request.headers.get("x-user")

    def get_role(self, user):
        return "admin" if user.startswith("root@") else "authenticated"

    def get_tenant_id(self, user):
        return user.split("@")[1] or None


def _payslips(**options):
    rules = {"access": "authenticated", "scope": "tenant", "tenant_field": "tenant", **options}
    app = FlashAPI([Model(Payslip, **rules)], database=":memory:", auth_backend=Auth())
    return app, TestClient(app.app)


def _as(user):
    return {"x-user": user}


def test_the_rules_of_the_list():
    app, api = _payslips(soft_delete=False)
    for user, team, hours in (("ann@acme", "red", 5), ("ann@acme", "blue", 7), ("bob@globex", "red", 100)):
        r = api.post("/api/payslips", json={"team": team, "hours": hours, "salary": 9, "pin": 1}, headers=_as(user))
        assert r.status_code == 201, r.text

    address = "/api/payslips/stats"
    assert api.get(address).status_code == 401
    assert api.get(address, headers=_as("eve@")).status_code == 403
    mine = api.get(address + "?metrics=sum:hours", headers=_as("ann@acme")).json()
    assert mine == {"data": [{"count": 2, "sum": {"hours": 12}}], "meta": {"total": 2, "truncated": False}}
    # the tenant of the caller cannot be replaced by a filter
    assert api.get(address + "?tenant=globex", headers=_as("ann@acme")).json()["meta"]["total"] == 0
    assert api.get(address, headers=_as("root@acme")).json()["meta"]["total"] == 3

    for query in ("metrics=max:salary", "groupBy=salary", "metrics=min:pin", "groupBy=pin"):
        refused = api.get(f"{address}?{query}", headers=_as("root@acme"))
        assert (refused.status_code, refused.json()["code"]) == (400, "INVALID_PARAMETER")
        assert "salary" not in refused.json()["detail"].partition("Available")[2]

    own = app.operations.stats("Payslip", user="ann@acme", group_by="team", metrics=["sum:hours"], sort="group,asc")
    assert [r["sum"]["hours"] for r in own["data"]] == [7, 5]
    assert app.operations.stats("Payslip", user="eve@")["meta"]["total"] == 0


def test_a_write_is_in_the_figures_at_once():
    _, api = _payslips(cache=True, cache_ttl=300)
    ann = _as("ann@acme")
    for count in (0, 1, 2):
        assert api.get("/api/payslips/stats", headers=ann).json()["meta"]["total"] == count
        api.post("/api/payslips", json={"team": "red"}, headers=ann)
    assert api.get("/api/payslips/stats", headers=_as("bob@globex")).json()["meta"]["total"] == 0


def test_deleted_records_are_counted_apart():
    class Note(BaseModel):
        text: str
    api = TestClient(FlashAPI([Model(Note, soft_delete=True)], database=":memory:").app)
    first = api.post("/api/notes", json={"text": "a"}).json()["data"]["id"]
    api.post("/api/notes", json={"text": "b"})
    api.delete(f"/api/notes/{first}")
    assert api.get("/api/notes/stats").json()["meta"]["total"] == 1
    assert api.get("/api/notes/stats?deleted=true&groupBy=text").json()["data"] == [{"group": "a", "count": 1}]


def test_the_route_can_be_left_out():
    class Memo(BaseModel):
        text: str
    for options in ({"stats": False}, {"exclude": ["list"]}):
        api = TestClient(FlashAPI([Model(Memo, **options)], database=":memory:").app)
        assert api.get("/api/memos/stats").status_code == 404
        assert "stats" not in api.get("/api/describe").json()["data"][0]["operations"]
        assert "/api/memos/stats" not in api.get("/openapi.json").json()["paths"]


def test_a_size_that_is_not_a_number(fruits):  # noqa: F811
    with pytest.raises(FlashAPIError):
        stats.plan(fruits[0], {"size": "many"})


def test_the_days_of_a_date_kept_as_text():
    class Visit(BaseModel):
        at: dt.datetime
    api = TestClient(FlashAPI([Visit], database=":memory:").app)
    for at in ("2026-01-01T10:00:00", "2026-01-01T12:00:00", "2026-01-02T00:00:00"):
        api.post("/api/visits", json={"at": at})
    assert api.get("/api/visits/stats?groupBy=at").json()["data"] == [
        {"group": "2026-01-01", "count": 2}, {"group": "2026-01-02", "count": 1}]
