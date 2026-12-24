"""The audit trail lives in the database of the application, on every adapter."""

import sqlite3

import pytest

django = pytest.importorskip("django")

import tests.test_listing  # noqa: F401  configures Django

import sqlalchemy as sa
from django.db import connection, models, transaction
from fastapi.testclient import TestClient
from flask import Flask
from sqlalchemy.orm import declarative_base

from flashapi import Model
from flashapi.features import audit
from flashapi.fastapi import FlashAPI
from flashapi.flask import register_models

Base = declarative_base()


class Memo(Base):
    __tablename__ = "memos"
    code = sa.Column(sa.Integer, primary_key=True)  # a key that is not named id
    text = sa.Column(sa.String(50))


class DjMemo(models.Model):
    text = models.CharField(max_length=50)

    class Meta:
        app_label = "audit_storage"


@pytest.fixture
def engine(tmp_path):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'app.db'}")
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


def _fastapi(engine, **options):
    client = TestClient(FlashAPI([Memo], engine=engine, **options).app, raise_server_exceptions=False)
    return lambda method, url, body=None: client.request(method, url, json=body)


def _flask(engine, **options):
    app = Flask(__name__)
    register_models(app, [Memo], engine=engine, **options)
    client = app.test_client()

    def call(method, url, body=None):
        response = client.open(url, method=method, json=body)
        response.json_body = response.get_json(silent=True)
        return response
    return call


@pytest.mark.parametrize("build", [_fastapi, _flask])
def test_sqlalchemy_history_survives_a_restart(engine, build):
    call = build(engine)
    call("POST", "/api/memos", {"text": "a"})
    call("PUT", "/api/memos/1", {"text": "b"})
    call("DELETE", "/api/memos/1")
    response = build(engine)("GET", "/api/memos/1/history")
    entries = (response.json_body if hasattr(response, "json_body") else response.json())["data"]
    assert [e["action"] for e in entries] == ["CREATE", "UPDATE", "DELETE"]
    assert entries[1]["changes"] == {"text": {"from": "a", "to": "b"}}


@pytest.mark.parametrize("build", [_fastapi, _flask])
def test_no_table_without_audit(engine, build):
    call = build(engine, audit=False)
    assert call("POST", "/api/memos", {"text": "a"}).status_code == 201
    assert audit.TABLE not in sa.inspect(engine).get_table_names()


def test_nothing_is_written_when_the_audit_cannot_be(engine, monkeypatch):
    def refused(self):
        raise PermissionError("no CREATE TABLE for this user")

    monkeypatch.setattr(audit.SQLAlchemyAuditLog, "_create_table", refused)
    call = _fastapi(engine)
    assert call("POST", "/api/memos", {"text": "a"}).status_code == 500
    assert call("GET", "/api/memos").json()["data"] == []


def test_the_table_of_an_older_version_gets_its_new_column():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE flash_audit_log (id INTEGER PRIMARY KEY, action TEXT, entity_type TEXT, entity_id TEXT, "
        "timestamp TEXT, performed_by TEXT, changes TEXT)"
    )
    conn.execute("INSERT INTO flash_audit_log VALUES (1, 'CREATE', 'Memo', '1', 'now', '', NULL)")
    log = audit.AuditLog(conn)
    log.record("DELETE", "Memo", 1)
    assert [e["via"] for e in log.get_history("Memo", 1)] == ["", ""]


def test_django_writes_to_the_database_even_in_a_transaction_that_is_undone():
    with connection.cursor() as cursor:
        cursor.execute(f"DROP TABLE IF EXISTS {audit.TABLE}")
    log = audit.DjangoAuditLog()
    with pytest.raises(ZeroDivisionError), transaction.atomic():
        log.record("CREATE", "DjMemo", 1)
        assert len(log.get_history("DjMemo", 1)) == 1
        1 / 0
    assert audit.TABLE not in connection.introspection.table_names()
    log.record("CREATE", "DjMemo", 2, performed_by="ann")  # the table is created again
    assert audit.DjangoAuditLog().get_history("DjMemo", 2)[0]["performedBy"] == "ann"
    assert audit.TABLE in connection.introspection.table_names()
