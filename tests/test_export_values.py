"""What is in the exported files, for values that spreadsheets and documents find hard."""

import csv
import datetime as dt
import enum
import io
import uuid
from decimal import Decimal

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import StaticPool

from flashapi import Model
from flashapi.fastapi import FlashAPI
from flashapi.features.export import export_csv, export_pdf, export_xlsx

openpyxl = pytest.importorskip("openpyxl")
Base = declarative_base()


class Status(enum.Enum):
    OPEN = "open"
    CLOSED = "closed"


class Parcel(Base):
    __tablename__ = "parcels"
    id = sa.Column(sa.Integer, primary_key=True)
    name = sa.Column(sa.String(100))
    price = sa.Column(sa.Numeric(10, 2))
    fragile = sa.Column(sa.Boolean)
    sent_on = sa.Column(sa.Date)
    packed_at = sa.Column(sa.DateTime)
    tags = sa.Column(sa.JSON)
    ref = sa.Column(sa.Uuid)
    status = sa.Column(sa.Enum(Status))


@pytest.fixture
def client():
    engine = sa.create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with sessionmaker(engine)() as session:
        session.add(Parcel(
            name='=1+1; "été"', price=Decimal("12.50"), fragile=True, sent_on=dt.date(2026, 1, 2),
            packed_at=dt.datetime(2026, 1, 2, 3, 4, 5), tags={"a": ["é"]}, ref=uuid.UUID(int=1), status=Status.OPEN,
        ))
        session.commit()
    return TestClient(FlashAPI([Model(Parcel, importable=True)], engine=engine, audit=False).app)


def rows(content: bytes) -> list[list[str]]:
    return list(csv.reader(io.StringIO(content.decode("utf-8-sig")), delimiter=";"))


def workbook(content: bytes) -> dict:
    header, row = openpyxl.load_workbook(io.BytesIO(content)).active.iter_rows(values_only=True)
    return dict(zip(header, row))


def test_columns_follow_the_model(client):
    assert rows(client.get("/api/parcels/export").content) == [
        ["id", "name", "price", "fragile", "sent_on", "packed_at", "tags", "ref", "status"],
        ["1", "'=1+1; \"été\"", "12.5", "true", "2026-01-02", "2026-01-02T03:04:05", '{"a": ["é"]}',
         str(uuid.UUID(int=1)), "open"],
    ]


def test_columns_asked_for_come_in_that_order(client):
    assert rows(client.get("/api/parcels/export?fields=status, id,unknown,id").content) == [["status", "id"], ["open", "1"]]


def test_the_search_of_the_list_applies(client):
    assert len(rows(client.get("/api/parcels/export?search=nothing").content)) == 1
    assert len(rows(client.get("/api/parcels/export?search=été").content)) == 2


@pytest.mark.parametrize("query", ["format=xml", "fields=nothing"])
def test_what_cannot_be_exported_is_refused(client, query):
    reply = client.get(f"/api/parcels/export?{query}")
    assert (reply.status_code, reply.json()["code"]) == (400, "INVALID_PARAMETER")


def test_a_workbook_holds_typed_values(client):
    found = workbook(client.get("/api/parcels/export?format=xlsx").content)
    assert found["sent_on"] == dt.datetime(2026, 1, 2)
    assert found["packed_at"] == dt.datetime(2026, 1, 2, 3, 4, 5)
    assert (found["price"], found["fragile"], found["tags"]) == (12.5, True, '{"a": ["é"]}')


@pytest.mark.parametrize(("value", "shown"), [
    ({"a": 1}, '{"a": 1}'), ([1, 2], "[1, 2]"), (uuid.UUID(int=1), str(uuid.UUID(int=1))), (Status.OPEN, "open"),
    (dt.datetime(2026, 1, 2, 3, tzinfo=dt.timezone(dt.timedelta(hours=1))), dt.datetime(2026, 1, 2, 2)),
    (dt.date(1850, 6, 1), "1850-06-01"), ("a\x0bb", "ab"), (2**60, str(2**60)), ("=1+1", "=1+1"),
])
def test_no_value_breaks_a_workbook(value, shown):
    assert workbook(export_xlsx([{"v": value}], ["v"])) == {"v": shown}


def test_a_negative_number_stays_a_number():
    assert rows(export_csv([{"a": -5, "b": "-5"}], ["a", "b"]))[1] == ["-5", "'-5"]


def test_an_export_can_be_imported_back(client):
    content = client.get("/api/parcels/export?fields=name,sent_on,tags").content
    report = client.post("/api/parcels/import", files={"file": ("p.csv", content)}).json()
    assert (report["imported"], report["errors"]) == (1, [])
    first, second = client.get("/api/parcels?sort=id").json()["data"]
    assert [second[k] for k in ("name", "sent_on", "tags")] == [first[k] for k in ("name", "sent_on", "tags")]


@pytest.mark.parametrize("row", [
    {"a": "word " * 5000, "b": "M" * 3000}, {"a": "<b>R&D</b>\nline", "b": None}, {"a": "été", "b": [1]},
])
def test_no_text_breaks_a_document(row):
    pytest.importorskip("reportlab")
    assert export_pdf([row], ["a", "b"]).startswith(b"%PDF")


def test_an_empty_or_very_wide_document():
    pytest.importorskip("reportlab")
    wide = [f"column_{i}" for i in range(60)]
    assert export_pdf([], ["a"]).startswith(b"%PDF")
    assert export_pdf([dict.fromkeys(wide, "some text")], wide).startswith(b"%PDF")


class Gadget(BaseModel):
    name: str
    tags: list[str] = []


def test_lists_of_a_generated_table_are_exported(tmp_path):
    client = TestClient(FlashAPI([Gadget], database=str(tmp_path / "g.db")).app)
    client.post("/api/gadgets", json={"name": "a", "tags": ["x", "y"]})
    reply = client.get("/api/gadgets/export?format=xlsx&fields=tags")
    assert workbook(reply.content) == {"tags": '["x", "y"]'}


# -- the values of SQLAlchemy columns in answers ------------------------------


def test_json_and_enum_columns_are_read_as_they_are_written(client):
    body = {"name": "n", "tags": {"b": [1]}, "status": "closed"}
    created = client.post("/api/parcels", json=body).json()["data"]
    assert {k: created[k] for k in body} == body
    assert client.post("/api/parcels", json={"name": "n", "status": "OPEN"}).json()["data"]["status"] == "open"


def test_an_unknown_choice_is_refused_and_nothing_is_stored(client):
    reply = client.post("/api/parcels", json={"name": "n", "status": "lost"})
    assert (reply.status_code, reply.json()["code"]) == (400, "VALIDATION_FAILED")
    assert reply.json()["details"][0]["field"] == "status"
    assert client.get("/api/parcels").json()["meta"]["totalElements"] == 1
