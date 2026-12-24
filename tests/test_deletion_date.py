"""Only a delete and a restore touch the deletion date: the right to update is not the right to delete."""

import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import declarative_base
from sqlalchemy.pool import StaticPool

from flashapi import Model
from flashapi.fastapi import FlashAPI

Base = declarative_base()


class Parcel(Base):
    __tablename__ = "deletion_date_parcels"
    id = sa.Column(sa.Integer, primary_key=True)
    name = sa.Column(sa.String(20))
    deleted_at = sa.Column(sa.DateTime)


def test_a_write_cannot_delete():
    engine = sa.create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    client = TestClient(FlashAPI([Model(Parcel, soft_delete=True)], engine=engine).app)
    date = {"deleted_at": "2024-01-01T00:00:00"}

    client.post("/api/parcels", json={"name": "a", **date})
    client.put("/api/parcels/1", json={"name": "b", **date})
    client.put("/api/parcels/bulk", json=[{"id": 1, **date}])

    assert [p["name"] for p in client.get("/api/parcels").json()["data"]] == ["b"]
    schemas = client.get("/openapi.json").json()["components"]["schemas"]
    assert "deleted_at" not in schemas["ParcelCreate"]["properties"]
    assert client.delete("/api/parcels/1").status_code == 204
    assert client.get("/api/parcels").json()["data"] == []
