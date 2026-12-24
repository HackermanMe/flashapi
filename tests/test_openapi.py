"""The OpenAPI document tells what the API really takes and returns: flashapi-types reads it."""

import pytest
from fastapi.testclient import TestClient
from flask import Flask
from pydantic import BaseModel, Field

from flashapi.fastapi import FlashAPI
from flashapi.flask import register_models


class Account(BaseModel):
    email: str
    password: str = Field(json_schema_extra={"flash": {"writeonly": True}})
    risk: int = Field(0, json_schema_extra={"flash": {"hidden": True}})
    age: int | None = None


def _fastapi():
    return TestClient(FlashAPI([Account], database=":memory:").app).get("/openapi.json").json(), "/api"


def _flask():
    app = Flask(__name__)
    register_models(app, [Account], database=":memory:")
    return app.test_client().get("/api/openapi.json").get_json(), ""


@pytest.mark.parametrize("build", [_fastapi, _flask])
def test_it_describes_what_comes_in_and_out(build):
    spec, base = build()
    schemas = spec["components"]["schemas"]
    assert set(schemas["Account"]["properties"]) == {"id", "email", "age"}
    assert schemas["Account"]["properties"]["age"]["type"] == ["integer", "null"]
    assert set(schemas["AccountCreate"]["properties"]) == {"email", "password", "age"}
    assert schemas["AccountCreate"]["required"] == ["email", "password"]
    assert spec["x-flashapi"]["entities"]["accounts"] == {
        "schema": "Account", "create": "AccountCreate", "key": "id",
        "operations": ["list", "read", "create", "update", "delete"], "filters": ["age", "email", "id"],
    }
    listed = spec["paths"][f"{base}/accounts"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert listed["properties"]["data"]["items"] == {"$ref": "#/components/schemas/Account"}
