"""Readiness probe and rate limiting."""

from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient
from flask import Flask
from sqlalchemy import Column, Integer, String, create_engine
from sqlalchemy.orm import declarative_base

from flashapi.fastapi import FlashAPI
from flashapi.features.health import get_health_check
from flashapi.flask import register_models

Base = declarative_base()


class Lamp(Base):
    __tablename__ = "lamps"
    id = Column(Integer, primary_key=True)
    name = Column(String)


@dataclass
class Chair:
    name: str


@pytest.mark.parametrize("framework", ["fastapi", "flask"])
def test_readiness_reaches_the_sqlalchemy_database(framework, tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'r.db'}")
    Base.metadata.create_all(engine)
    checks = get_health_check()._checks
    before = dict(checks)
    try:
        if framework == "flask":
            app = Flask(__name__)
            register_models(app, [Lamp], engine=engine)
            response = app.test_client().get("/ready")
        else:
            response = TestClient(FlashAPI([Lamp], engine=engine).app).get("/ready")
        assert response.status_code == 200
    finally:
        checks.clear()
        checks.update(before)


def test_flask_counts_each_request_once(tmp_path):
    app = Flask(__name__)
    register_models(app, [Chair], database=str(tmp_path / "c.db"), rate_limit=3)
    client = app.test_client()
    responses = [client.get("/api/chairs") for _ in range(4)]
    assert [r.status_code for r in responses] == [200, 200, 200, 429]
    assert [r.headers["X-RateLimit-Remaining"] for r in responses[:3]] == ["2", "1", "0"]
