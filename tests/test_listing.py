"""Lists in SQL and lists in Python must give the same answer, on every storage."""

import datetime as dt
import itertools
from dataclasses import dataclass
from decimal import Decimal

import pytest

django = pytest.importorskip("django")

from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=[], ALLOWED_HOSTS=["*"], USE_TZ=True,
        ROOT_URLCONF="tests.test_security_django",
    )
    django.setup()

import sqlalchemy as sa
from django.db import connection, models
from fastapi.testclient import TestClient
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import StaticPool

from flashapi import Model
from flashapi.core import listing
from flashapi.core.problem import FlashAPIError
from flashapi.fastapi import FlashAPI
from flashapi.inspectors import inspect_model
from flashapi.storage.auto import AutoStorage
from flashapi.storage.base import Storage
from flashapi.storage.orm import DjangoORMStorage
from flashapi.storage.sqlalchemy import SQLAlchemyStorage

ROWS = [
    {"name": "Apple 100%", "qty": 3, "price": 1.5, "ok": True, "day": dt.date(2024, 1, 2), "team": "red"},
    {"name": "apple_pie", "qty": 10, "price": 12.25, "ok": False, "day": dt.date(2024, 3, 1), "team": "red"},
    {"name": "Banana", "qty": None, "price": None, "ok": None, "day": None, "team": "blue"},
    {"name": "Éclair", "qty": 3, "price": 2.0, "ok": True, "day": dt.date(2023, 12, 31), "team": "blue"},
    {"name": "cherry!", "qty": -1, "price": 0.0, "ok": False, "day": dt.date(2024, 1, 2), "team": "red"},
    {"name": "apple100", "qty": 7, "price": 1.5, "ok": True, "day": dt.date(2025, 1, 1), "team": "blue"},
]


@dataclass
class Fruit:
    name: str
    qty: int | None = None
    price: float | None = None
    ok: bool | None = None
    day: dt.date | None = None
    team: str = ""


Base = declarative_base()


class SaFruit(Base):
    __tablename__ = "sa_fruits"
    id = sa.Column(sa.Integer, primary_key=True)
    name = sa.Column(sa.String(50))
    qty = sa.Column(sa.Integer)
    price = sa.Column(sa.Numeric(10, 2))
    ok = sa.Column(sa.Boolean)
    day = sa.Column(sa.Date)
    team = sa.Column(sa.Text)


class DjFruit(models.Model):
    name = models.CharField(max_length=50)
    qty = models.IntegerField(null=True)
    price = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    ok = models.BooleanField(null=True)
    day = models.DateField(null=True)
    team = models.TextField()

    class Meta:
        app_label = "listing"


def _auto():
    schema = inspect_model(Fruit)
    storage = AutoStorage(":memory:")
    storage.ensure_table(schema, soft_delete=False)
    for row in ROWS:
        storage.create(schema.plural, {**row, "day": row["day"] and row["day"].isoformat()})
    yield schema, storage


def _sqlalchemy():
    engine = sa.create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    storage = SQLAlchemyStorage(sessionmaker(bind=engine), SaFruit)
    for row in ROWS:
        storage.create("sa_fruits", {**row, "price": None if row["price"] is None else Decimal(str(row["price"]))})
    yield inspect_model(SaFruit), storage


def _django():
    with connection.schema_editor() as editor:
        editor.create_model(DjFruit)
    storage = DjangoORMStorage(DjFruit)
    for row in ROWS:
        storage.create("dj_fruits", row)
    yield inspect_model(DjFruit), storage
    with connection.schema_editor() as editor:
        editor.delete_model(DjFruit)


@pytest.fixture(scope="module", params=[_auto, _sqlalchemy, _django], ids=["auto", "sqlalchemy", "django"])
def fruits(request):
    yield from request.param()


FILTERS = [
    {}, {"name": "Banana"}, {"name.eq": "banana"}, {"name.neq": "Banana"}, {"name.contains": "APPLE"},
    {"name.contains": "100%"}, {"name.contains": "e_p"}, {"name.contains": "!"}, {"name.startswith": "app"},
    {"name.endswith": "0"}, {"name.contains": "éc"}, {"name.in": "Banana, cherry!"},
    {"qty": "3"}, {"qty.neq": "3"}, {"qty.gt": "3"}, {"qty.gte": "3"}, {"qty.lt": "3"}, {"qty.lte": "3"},
    {"qty.in": "3,7"}, {"qty.isnull": "true"}, {"qty.isnull": "false"}, {"qty": "abc"}, {"qty.gt": "x"},
    {"qty": str(2**80)}, {"qty.contains": "1"}, {"price": "1.5"}, {"price.gt": "1.5"}, {"price": "nan"},
    {"ok": "true"}, {"ok": "false"}, {"ok.neq": "true"}, {"ok": "yes"},
    {"day": "2024-01-02"}, {"day.gt": "2024-01-02"}, {"day.lte": "2024-01-02"}, {"day.gt": "2024"},
    {"qty": "3", "ok": "true", "price.lt": "2"}, {"id.gt": "2"}, {"id.in": "1,3"},
    {"search": "apple"}, {"search": "100%"}, {"search": "É"}, {"search": "red", "ok": "true"}, {"search": "3"},
]
SORTS = [None, "qty", "qty,desc", "price,desc", "day", "ok", "id,desc"]


def _ids(answer):
    items, total = answer
    return [i["id"] for i in items], total


@pytest.mark.parametrize("params", FILTERS, ids=str)
def test_sql_answers_like_python(fruits, params, monkeypatch):
    schema, storage = fruits
    monkeypatch.setattr(schema, "strict_filters", False)  # values that cannot be read must not differ either
    for sort, (page, size), scope in itertools.product(SORTS, [(0, None), (0, 2), (1, 2), (9, 2)], [{}, {"team": "red"}]):
        query = listing.build_query(schema, {**params, "sort": sort}, scope=scope, page=page, size=size)
        with_sql = _ids(listing.fetch(storage, schema, query))
        with monkeypatch.context() as patch:
            patch.setattr(type(storage), "query", Storage.query)
            assert with_sql == _ids(listing.fetch(storage, schema, query)), (sort, page, size, scope)


@pytest.mark.parametrize("params", [{}, {"name.contains": "apple"}, {"qty.in": "3,7"}, {"ok": "true"}, {"search": "apple"}])
def test_common_queries_never_read_the_whole_table(fruits, params, monkeypatch):
    schema, storage = fruits
    monkeypatch.setattr(type(storage), "list_all", lambda *a, **k: pytest.fail("the whole table was read"))
    query = listing.build_query(schema, {**params, "sort": "qty,desc"}, scope={"team": "red"}, size=2)
    assert listing.fetch(storage, schema, query)[1] > 0


def test_a_page_too_far_is_empty(fruits):
    schema, storage = fruits
    assert _ids(listing.fetch(storage, schema, listing.build_query(schema, {}, page=10**30, size=100))) == ([], len(ROWS))


def test_an_id_that_cannot_exist_is_not_found(fruits):
    schema, storage = fruits
    for item_id in (2**80, "abc", 999):
        assert storage.get(schema.plural, item_id) is None
        assert storage.get_any(schema.plural, item_id) is None


def test_booleans_come_back_as_booleans(fruits):
    schema, storage = fruits
    assert storage.get(schema.plural, 1)["ok"] is True


@pytest.mark.parametrize("params, code", [
    ({"nam": "x"}, "UNKNOWN_FILTER"), ({"qty__gt": "1"}, "UNKNOWN_FILTER"), ({"qty.above": "1"}, "UNKNOWN_FILTER"),
    ({"sort": "nope,desc"}, "UNSUPPORTED_SORT"),
])
def test_a_typo_is_refused(params, code):
    schema = inspect_model(Fruit)
    with pytest.raises(FlashAPIError) as refused:
        listing.build_query(schema, params)
    assert (refused.value.code, refused.value.status) == (code, 400)
    schema.strict_filters = False
    assert listing.build_query(schema, params).filters == []


@pytest.mark.parametrize("params, code", [
    ({"qty": "abc"}, "INVALID_NUMBER"), ({"qty.in": "1,x"}, "INVALID_NUMBER"), ({"price.gt": "nan"}, "INVALID_NUMBER"),
    ({"day.gt": "2024"}, "INVALID_DATE"),
])
def test_a_value_the_field_cannot_hold_is_refused(params, code):
    with pytest.raises(FlashAPIError) as refused:
        listing.build_query(inspect_model(Fruit), params)
    assert (refused.value.code, refused.value.status) == (code, 400)


def test_text_operators_take_any_value():
    params = {"qty.contains": "x", "day.startswith": "2024", "qty.isnull": "true", "name": "3"}
    assert len(listing.build_query(inspect_model(Fruit), params).filters) == 4


def test_routes_share_the_rules():
    client = TestClient(FlashAPI([Model(Fruit)], database=":memory:").app)
    for name in ("a", "b"):
        client.post("/api/fruits", json={"name": name, "ok": name == "a"})
    assert [f["name"] for f in client.get("/api/fruits?ok=true").json()["data"]] == ["a"]
    for url in ("/api/fruits?nam=a", "/api/fruits/export?nam=a"):
        assert client.get(url).json()["code"] == "UNKNOWN_FILTER"
    relaxed = TestClient(FlashAPI([Fruit], database=":memory:", strict_filters=False).app)
    assert relaxed.get("/api/fruits?token=abc").status_code == 200


def test_every_type_of_a_pydantic_model_can_be_stored():
    from uuid import UUID

    from pydantic import BaseModel

    class Event(BaseModel):
        name: str
        tags: list[str] | None = None
        extra: dict | None = None
        ref: UUID | None = None
        at: dt.datetime | None = None
        cost: Decimal | None = None
        public: bool | None = None

    client = TestClient(FlashAPI([Event], database=":memory:").app)
    sent = {
        "name": "x", "tags": ["a", "b"], "extra": {"k": [1]}, "ref": "6f0c1f5e-3c59-4a8e-9a57-0d6b8b6d3f10",
        "at": "2024-01-02T10:00:00", "cost": 1.5, "public": False,
    }
    created = client.post("/api/events", json=sent)
    assert created.status_code == 201, created.text
    assert client.get("/api/events/1").json()["data"] == {"id": 1, **sent}
    assert client.get("/api/events?at.gte=2024-01-02T10:00:00&public=false").json()["meta"]["totalElements"] == 1


def test_annotations_written_as_text_are_understood():
    from flashapi.core.schema import FieldType

    @dataclass
    class Late:
        n: "int"
        ok: "bool | None" = None

    assert [f.type for f in inspect_model(Late).fields[1:]] == [FieldType.INTEGER, FieldType.BOOLEAN]


def test_the_built_in_storage_applies_the_defaults_of_the_model():
    client = TestClient(FlashAPI([Model(Fruit)], database=":memory:").app)
    assert client.post("/api/fruits", json={"name": "a"}).json()["data"]["team"] == ""
