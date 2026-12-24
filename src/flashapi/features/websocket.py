"""WebSocket real-time events - broadcasts CRUD events to connected clients.

Protocol: raw WebSocket with JSON messages (compatible with the spec's event format).
Clients subscribe to topics via a SUBSCRIBE message, server pushes events.

Message format (server → client):
{
  "type": "ENTITY_CREATED" | "ENTITY_UPDATED" | "ENTITY_DELETED" | "ENTITY_RESTORED",
  "entity": "Eleve",
  "path": "eleves",
  "data": { ... },
  "timestamp": "2026-07-14T15:30:00Z"
}

Subscribe message (client → server):
{
  "action": "subscribe",
  "topic": "/topic/entities" | "/topic/{entity}" | "/topic/{path}"
}

Unsubscribe message (client → server):
{
  "action": "unsubscribe",
  "topic": "/topic/entities" | "/topic/{entity}" | "/topic/{path}"
}
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

MAX_TOPICS = 100
MAX_TOPIC_LENGTH = 200


class WebSocketHub:
    """In-memory pub/sub hub for WebSocket connections.

    Framework adapters register connections and call broadcast() on CRUD events.
    """

    def __init__(self) -> None:
        self._subscribers: dict[str, set] = {}

    def handle(self, text: str, connection) -> None:
        """A message of a client. Anything that is not a valid request is ignored."""
        try:
            message = json.loads(text)
        except ValueError:
            return
        if not isinstance(message, dict):
            return
        action, topic = message.get("action"), message.get("topic")
        if not isinstance(topic, str) or not topic:
            return
        if action == "subscribe":
            held = sum(connection in subscribers for subscribers in self._subscribers.values())
            if len(topic) <= MAX_TOPIC_LENGTH and held < MAX_TOPICS:
                self.subscribe(topic, connection)
        elif action == "unsubscribe":
            self.unsubscribe(topic, connection)

    def subscribe(self, topic: str, connection) -> None:
        if topic not in self._subscribers:
            self._subscribers[topic] = set()
        self._subscribers[topic].add(connection)

    def unsubscribe(self, topic: str, connection) -> None:
        if topic in self._subscribers:
            self._subscribers[topic].discard(connection)
            if not self._subscribers[topic]:
                del self._subscribers[topic]

    def remove_connection(self, connection) -> None:
        for topic in list(self._subscribers.keys()):
            self._subscribers[topic].discard(connection)
            if not self._subscribers[topic]:
                del self._subscribers[topic]

    def get_subscribers(self, entity: str, path: str | None = None) -> set:
        global_subs = self._subscribers.get("/topic/entities", set())
        entity_subs = self._subscribers.get(f"/topic/{entity.lower()}", set())
        path_subs = self._subscribers.get(f"/topic/{path}", set()) if path else set()
        return global_subs | entity_subs | path_subs

    def build_message(self, event_type: str, entity: str, data: dict | None = None, path: str | None = None) -> str:
        message = {
            "type": event_type,
            "entity": entity,
            "data": data or {},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        if path:
            message["path"] = path  # the one of the routes
        return json.dumps(message, default=str)


class _WithToken:
    """A handshake whose token came in the address, seen as if it had come in its header."""

    def __init__(self, request, token: str) -> None:
        self._request = request
        self.headers = {**dict(request.headers), "Authorization": f"Bearer {token}", "authorization": f"Bearer {token}"}

    def __getattr__(self, name: str):
        return getattr(self._request, name)


def with_token(request):
    """Browsers cannot add a header to a WebSocket: the client sends ?token= instead."""
    args = getattr(request, "query_params", None)
    token = (request.args if args is None else args).get("token")
    return _WithToken(request, token) if token and not request.headers.get("authorization") else request


_hub = WebSocketHub()


def get_hub() -> WebSocketHub:
    return _hub


def broadcast_event(
    entity: str, event_type: str, data: dict | None = None, *, allow=None, path: str | None = None,
) -> None:
    """Broadcast an event to all subscribers. Called by adapters after CRUD ops.

    This is a no-op if no WebSocket connections are active (zero overhead).
    """
    hub = get_hub()
    subscribers = hub.get_subscribers(entity, path)
    if allow is not None:
        subscribers = {conn for conn in subscribers if allow(conn)}
    if not subscribers:
        return

    message = hub.build_message(event_type, entity, data, path)

    dead = set()
    for conn in subscribers:
        try:
            conn.send_message(message)
        except Exception:
            dead.add(conn)

    for conn in dead:
        hub.remove_connection(conn)


async def broadcast_event_async(
    entity: str, event_type: str, data: dict | None = None, *, allow=None, path: str | None = None,
) -> None:
    """Async version of broadcast_event for FastAPI/async frameworks."""
    hub = get_hub()
    subscribers = hub.get_subscribers(entity, path)
    if allow is not None:
        subscribers = {conn for conn in subscribers if allow(conn)}
    if not subscribers:
        return

    message = hub.build_message(event_type, entity, data, path)

    dead = set()
    for conn in subscribers:
        try:
            await conn.send_message(message)
        except Exception:
            dead.add(conn)

    for conn in dead:
        hub.remove_connection(conn)


EVENT_MAP = {
    "CREATE": "ENTITY_CREATED",
    "UPDATE": "ENTITY_UPDATED",
    "DELETE": "ENTITY_DELETED",
    "RESTORE": "ENTITY_RESTORED",
}
