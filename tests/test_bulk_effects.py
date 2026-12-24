"""A bulk write leaves the same traces as the same writes done one by one."""

from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient
from flask import Flask

from flashapi import Model
from flashapi.fastapi import FlashAPI
from flashapi.features import websocket
from flashapi.features.webhooks import WebhookDispatcher
from flashapi.flask import register_models


@dataclass
class Parcel:
    name: str


@pytest.mark.parametrize("framework", ["fastapi", "flask"])
def test_bulk_writes_are_audited_and_announced(framework, tmp_path, monkeypatch):
    hooks, events = [], []
    monkeypatch.setattr(WebhookDispatcher, "dispatch", lambda self, *a: hooks.append(a[0]))

    async def publish_async(entity, event, **kwargs):
        events.append(event)

    monkeypatch.setattr(websocket, "broadcast_event_async", publish_async)
    monkeypatch.setattr(websocket, "broadcast_event", lambda entity, event, **kwargs: events.append(event))

    options = {"database": str(tmp_path / "p.db"), "webhook_urls": ["http://hooks.invalid"]}
    models = [Model(Parcel, soft_delete=False)]
    if framework == "flask":
        app = Flask(__name__)
        register_models(app, models, **options)
        client = app.test_client()
        send = lambda method, url, json: client.open(url, method=method, json=json)  # noqa: E731
        read = lambda url: client.get(url).get_json()["data"]  # noqa: E731
    else:
        client = TestClient(FlashAPI(models, **options).app)
        send = lambda method, url, json: client.request(method, url, json=json)  # noqa: E731
        read = lambda url: client.get(url).json()["data"]  # noqa: E731

    send("POST", "/api/parcels/bulk", [{"name": "a"}])
    send("PUT", "/api/parcels/bulk", [{"id": 1, "name": "b"}])
    send("DELETE", "/api/parcels/bulk", [1, 999])

    history = read("/api/parcels/1/history")
    assert [entry["action"] for entry in history] == ["DELETE", "UPDATE", "CREATE"]
    assert history[1]["changes"]["name"] == {"from": "a", "to": "b"}
    assert hooks == ["CREATE", "UPDATE", "DELETE"]
    assert len(events) == 3
