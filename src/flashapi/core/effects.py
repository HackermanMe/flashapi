"""What follows a write, shared by the single and bulk routes of every adapter."""

from __future__ import annotations

from flashapi.core.visibility import filter_response


def record_write(
    schema, action: str, record: dict, *, old: dict | None = None, by: str = "",
    audit=None, webhook=None, metrics=None,
) -> None:
    """Count, audit and send the webhook of a CREATE, UPDATE or DELETE. `old` is for UPDATE."""
    record_id = (old or record).get(schema.key, "")
    if metrics:
        metrics.record(action, schema.name, str(record_id))
    if audit and schema.audit:
        audit.record(action, schema.name, record_id, performed_by=by, old_data=old, new_data=record)
    if webhook:
        data = {} if action == "DELETE" else filter_response(record, schema)
        webhook.dispatch(action, schema.name, record_id, data)
