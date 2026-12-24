"""Import of a spreadsheet: template, dry run, all-or-nothing and partial modes, row-by-row report."""

import io
from dataclasses import dataclass

import openpyxl
import pytest
from fastapi.testclient import TestClient
from flask import Flask

from flashapi import FlashAPIError, Model
from flashapi.fastapi import FlashAPI
from flashapi.features.auth import AuthBackend
from flashapi.flask import register_models


@dataclass
class Item:
    name: str
    qty: int = 0
    price: float = 0.0
    active: bool = True
    tenant: str = ""


class Auth(AuthBackend):
    def authenticate(self, request):
        return request.headers.get("x-user")

    def get_role(self, user):
        return "viewer" if user.startswith("view") else "authenticated"

    def get_tenant_id(self, user):
        return user.split("@")[1]


ANN, VIEWER = {"x-user": "ann@acme"}, {"x-user": "view@acme"}
RULES = {
    "access": {"list": "authenticated", "read": "authenticated", "create": "authenticated"},
    "scope": "tenant", "tenant_field": "tenant", "importable": True, "import_max_rows": 4,
}
GOOD = "name,qty,price,active\nbolt,3,1.5,true\nnut,5,0.25,0\n"


class Reply:
    def __init__(self, status, body, content_type, raw):
        self.status, self.body, self.type, self.raw = status, body, content_type, raw


def build(framework, tmp_path, **rules):
    options = {"database": str(tmp_path / "s.db"), "auth_backend": Auth()}
    models = [Model(Item, **{**RULES, **rules})]
    if framework == "flask":
        app = Flask(__name__)
        ops = register_models(app, models, **options)
        client = app.test_client()

        def send(method, url, headers=None, file=None):
            data = None if file is None else {"file": (io.BytesIO(file[1]), file[0])}
            r = client.open(url, method=method.upper(), headers=headers, data=data, content_type="multipart/form-data" if data else None)
            return Reply(r.status_code, r.get_json(silent=True), r.mimetype, r.data)
    else:
        flash = FlashAPI(models, **options)
        ops = flash.operations
        client = TestClient(flash.app)

        def send(method, url, headers=None, file=None):
            r = client.request(method, url, headers=headers, files=None if file is None else {"file": file})
            body = r.json() if r.headers.get("content-type", "").startswith(("application/json", "application/problem")) else None
            return Reply(r.status_code, body, r.headers.get("content-type", "").split(";")[0], r.content)
    return send, ops


@pytest.fixture(params=["fastapi", "flask"])
def shop(request, tmp_path):
    return build(request.param, tmp_path)


def csv(text, name="items.csv"):
    return name, text.encode()


def names(ops):
    return sorted(i["name"] for i in ops.list(Item, user=ANN["x-user"], size=50).items)


def test_an_entity_is_not_importable_unless_it_says_so(tmp_path):
    send, _ = build("fastapi", tmp_path, importable=False)
    assert send("post", "/api/items/import", ANN, csv(GOOD)).status in (404, 405)


def test_the_template_lists_what_can_be_imported(shop):
    send, _ = shop
    reply = send("get", "/api/items/import/template", ANN)
    assert reply.status == 200
    assert reply.raw.decode("utf-8-sig").strip() == "name;qty;price;active"  # no id, no tenant


def test_the_xlsx_template_is_a_workbook(shop):
    send, _ = shop
    reply = send("get", "/api/items/import/template?format=xlsx", ANN)
    sheet = openpyxl.load_workbook(io.BytesIO(reply.raw)).active
    assert [c.value for c in sheet[1]] == ["name", "qty", "price", "active"]


def test_a_file_creates_records_as_the_caller(shop):
    send, ops = shop
    reply = send("post", "/api/items/import", ANN, csv(GOOD))
    assert (reply.status, reply.body) == (200, {"dryRun": False, "total": 2, "imported": 2, "errors": []})
    nut = next(i for i in ops.list(Item, user=ANN["x-user"]).items if i["name"] == "nut")
    assert (nut["qty"], nut["price"], nut["active"], nut["tenant"]) == (5, 0.25, 0, "acme")
    assert ops.history(Item, nut["id"], user=ANN["x-user"])[-1]["performedBy"] == "ann@acme"


def test_a_dry_run_writes_nothing(shop):
    send, ops = shop
    reply = send("post", "/api/items/import?dryRun=true", ANN, csv(GOOD))
    assert (reply.status, reply.body["dryRun"], reply.body["imported"]) == (200, True, 2)
    assert names(ops) == []


def test_one_bad_row_refuses_the_whole_file_by_default(shop):
    send, ops = shop
    reply = send("post", "/api/items/import", ANN, csv("name,qty\nbolt,3\nnut,many\n"))
    assert reply.status == 422
    assert [(e["row"], e["column"], e["code"]) for e in reply.body["errors"]] == [(3, "qty", "INVALID_NUMBER")]
    assert reply.body["imported"] == 0
    assert names(ops) == []


def test_partial_mode_keeps_the_valid_rows(shop):
    send, ops = shop
    reply = send("post", "/api/items/import?mode=partial", ANN, csv("name,qty\nbolt,3\nnut,many\nwasher,1\n"))
    assert (reply.status, reply.body["imported"], reply.body["total"]) == (200, 2, 3)
    assert [e["row"] for e in reply.body["errors"]] == [3]
    assert names(ops) == ["bolt", "washer"]


def test_an_empty_cell_is_null_and_a_required_field_then_fails(shop):
    send, _ = shop
    reply = send("post", "/api/items/import", ANN, csv("name,qty\n,3\n"))
    assert reply.status == 422
    assert reply.body["errors"][0]["code"] == "VALIDATION_FAILED" and reply.body["errors"][0]["row"] == 2


def test_the_separator_is_detected(shop):
    send, ops = shop
    reply = send("post", "/api/items/import", ANN, csv("name;qty\nbolt;3\n"))
    assert reply.status == 200 and names(ops) == ["bolt"]


def test_a_boolean_must_be_readable(shop):
    send, _ = shop
    reply = send("post", "/api/items/import", ANN, csv("name,active\nbolt,maybe\n"))
    assert reply.body["errors"][0]["code"] == "INVALID_BOOLEAN"


@pytest.mark.parametrize("header,code", [
    ("name,colour", "UNKNOWN_COLUMN"), ("name,tenant", "UNKNOWN_COLUMN"), ("name,id", "UNKNOWN_COLUMN"),
    ("name,qty,qty", "DUPLICATE_COLUMN"),
])
def test_a_column_that_cannot_be_imported_refuses_the_file(shop, header, code):
    send, ops = shop
    cells = ",".join(["x"] * (header.count(",") + 1))
    reply = send("post", "/api/items/import", ANN, csv(f"{header}\n{cells}\n"))
    assert (reply.status, reply.body["code"]) == (400, code)
    assert names(ops) == []


def test_too_many_rows_are_refused(shop):
    send, _ = shop
    reply = send("post", "/api/items/import", ANN, csv("name\n" + "x\n" * 5))
    assert (reply.status, reply.body["code"]) == (413, "TOO_MANY_ROWS")


def test_a_file_that_is_not_utf8_is_refused(shop):
    send, _ = shop
    reply = send("post", "/api/items/import", ANN, ("a.csv", "name\ncaf\xe9\n".encode("latin-1")))
    assert (reply.status, reply.body["code"]) == (400, "FILE_NOT_UTF8")


def test_a_request_without_a_file_is_refused(shop):
    send, _ = shop
    reply = send("post", "/api/items/import", ANN)
    assert (reply.status, reply.body["code"]) == (400, "FILE_MISSING")


def test_importing_needs_the_right_to_create(tmp_path):
    send, ops = build("fastapi", tmp_path, access={"list": "authenticated", "create": "admin"})
    assert send("post", "/api/items/import", None, csv(GOOD)).status == 401
    assert send("post", "/api/items/import", ANN, csv(GOOD)).status == 403
    assert send("get", "/api/items/import/template", ANN).status == 403
    assert names(ops) == []


def test_the_csv_report_lists_the_errors(shop):
    send, _ = shop
    reply = send("post", "/api/items/import?mode=partial&report=csv", ANN, csv("name,qty\nbolt,x\n"))
    assert reply.type == "text/csv"
    assert reply.raw.decode("utf-8-sig").splitlines()[0] == "row,column,code,message"


def test_an_xlsx_file_is_imported_like_a_csv(shop):
    send, ops = shop
    book = openpyxl.Workbook()
    book.active.append(["name", "qty"])
    book.active.append(["bolt", 7])
    out = io.BytesIO()
    book.save(out)
    reply = send("post", "/api/items/import", ANN, ("items.xlsx", out.getvalue()))
    assert (reply.status, reply.body["imported"]) == (200, 1)
    assert ops.list(Item, user=ANN["x-user"]).items[0]["qty"] == 7


class FlakyOps:
    """Accepts every check, then refuses the second row when it is written, as a unique key would."""

    def __init__(self):
        self.created, self.discarded = [], []

    def check_create(self, entity, data, **kw):
        pass

    def create(self, entity, data, **kw):
        if len(self.created) == 1:
            raise FlashAPIError("DUPLICATE_VALUE", "This value already exists")  # as FlashOperations does
        self.created.append(data)
        return data

    def discard(self, entity, record):
        self.discarded.append(record)


@pytest.mark.parametrize("mode,status,kept", [("all", 422, 0), ("partial", 200, 1)])
def test_a_refusal_of_the_database_is_reported_and_undone_in_all_mode(tmp_path, mode, status, kept):
    from flashapi.core.importing import run

    schema = FlashAPI([Model(Item)], database=str(tmp_path / "s.db")).operations._schemas[Item]
    ops = FlakyOps()
    code, report = run(ops, schema, None, b"name\nbolt\nnut\n", "items.csv", mode=mode)
    assert code == status
    assert [(e["row"], e["code"]) for e in report["errors"]] == [(3, "DUPLICATE_VALUE")]
    assert report["imported"] == kept and len(ops.discarded) == (1 if mode == "all" else 0)
