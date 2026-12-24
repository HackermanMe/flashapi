"""Import of a CSV or XLSX file: the same rules as a create, one row at a time, with a report per row."""

from __future__ import annotations

import csv
import io
import json
import math
import uuid
from datetime import date, datetime, time
from typing import Any

from flashapi.core.operations import FlashAPIError
from flashapi.core.schema import FieldType, ModelSchema
from flashapi.core.visibility import writable_fields
from flashapi.features.export import looks_like_formula
from flashapi.features.filtering import UNREADABLE

MODES = ("all", "partial")
MAX_BYTES = 10 * 1024 * 1024
_TRUE, _FALSE = {"true", "1"}, {"false", "0"}


class ImportRefused(Exception):
    """The file cannot be used at all: nothing was read as rows."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def columns(schema: ModelSchema) -> list:
    """The fields a file may fill: what a client may write, minus what the server decides."""
    server = {schema.tenant_field, schema.owner_field, schema.current_user_field,
              f"{schema.current_user_field}_id" if schema.current_user_field else None, "deleted_at"}
    allowed = writable_fields(schema)
    return [f for f in schema.fields if f.name in allowed and f.name not in server and f.type != FieldType.BINARY]


def template(schema: ModelSchema, fmt: str) -> tuple[bytes, str]:
    from flashapi.features.export import CONTENT_TYPES, EXPORTERS

    if fmt not in ("csv", "xlsx"):
        raise ImportRefused("INVALID_PARAMETER", f"Unsupported format: {fmt}. Use csv or xlsx")
    try:
        return EXPORTERS[fmt]([], [f.name for f in columns(schema)]), CONTENT_TYPES[fmt]
    except ImportError as e:
        raise ImportRefused("FORMAT_UNAVAILABLE", str(e)) from e


# -- reading the file ---------------------------------------------------------


def _table(raw: bytes, filename: str) -> list[list[Any]]:
    if raw[:2] == b"PK" or filename.lower().endswith(".xlsx"):
        try:
            import openpyxl
        except ImportError as e:
            raise ImportRefused("FORMAT_UNAVAILABLE", "openpyxl is required for XLSX import: pip install openpyxl") from e
        try:
            sheet = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True).active
            return [list(row) for row in sheet.iter_rows(values_only=True)]
        except Exception as e:
            raise ImportRefused("FILE_UNREADABLE", "The file is not a readable spreadsheet") from e
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise ImportRefused("FILE_NOT_UTF8", "The file must be encoded in UTF-8") from e
    head = text.split("\n", 1)[0]
    separator = max((",", ";", "\t"), key=head.count)
    rows = csv.reader(io.StringIO(text, newline=""), delimiter=separator)
    # exports put a quote before text that looks like a formula: take it off
    return [[cell[1:] if cell.startswith("'") and looks_like_formula(cell) else cell for cell in row] for row in rows]


def _blank(cell: Any) -> bool:
    return cell is None or (isinstance(cell, str) and not cell.strip())


def _read(raw: bytes, filename: str, allowed: dict, max_rows: int) -> tuple[list[str], list[tuple[int, list]]]:
    table = _table(raw, filename)
    if not table or all(_blank(c) for c in table[0]):
        raise ImportRefused("HEADER_MISSING", "The first row must name the columns")
    header = [("" if c is None else str(c)).strip() for c in table[0]]
    for name in header:
        if not name:
            raise ImportRefused("UNNAMED_COLUMN", "A column has no name")
        if header.count(name) > 1:
            raise ImportRefused("DUPLICATE_COLUMN", f"Column {name} appears more than once")
        if name not in allowed:
            raise ImportRefused("UNKNOWN_COLUMN", f"Column {name} cannot be imported")
    rows = [(n, row) for n, row in enumerate(table[1:], start=2) if not all(_blank(c) for c in row)]
    if len(rows) > max_rows:
        raise ImportRefused("TOO_MANY_ROWS", f"A file may hold at most {max_rows} rows", 413)
    return header, rows


# -- one cell -----------------------------------------------------------------


class _Unreadable(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


def _cell(field, cell: Any) -> Any:
    """A cell as the value of its field. Raises _Unreadable."""
    if _blank(cell):
        return None
    kind = field.type
    text = cell.strip() if isinstance(cell, str) else cell
    bad = UNREADABLE.get(kind, "INVALID_VALUE")
    try:
        value = _convert(kind, text, cell, bad)
    except (ValueError, TypeError) as e:
        raise _Unreadable(bad, f"Cannot read {str(cell)!r}") from e
    _constrain(field, value)
    return value


def _convert(kind: FieldType, text: Any, cell: Any, bad: str) -> Any:
    if kind == FieldType.INTEGER:
        if isinstance(text, float) and not text.is_integer():
            raise _Unreadable(bad, "Not a whole number")
        return int(text)
    if kind == FieldType.FLOAT:
        value = float(text)
        if not math.isfinite(value):
            raise _Unreadable(bad, "Not a number")
        return value
    if kind == FieldType.BOOLEAN:
        word = str(text).lower()
        if word not in _TRUE | _FALSE:
            raise _Unreadable(bad, "Use true, false, 1 or 0")
        return word in _TRUE
    if kind == FieldType.DATE:
        return text.date() if isinstance(text, datetime) else text if isinstance(text, date) else date.fromisoformat(text)
    if kind == FieldType.DATETIME:
        return text if isinstance(text, datetime) else datetime.fromisoformat(text)
    if kind == FieldType.TIME:
        return text if isinstance(text, time) else time.fromisoformat(text)
    if kind == FieldType.UUID:
        return str(uuid.UUID(str(text)))
    if kind == FieldType.JSON:
        return json.loads(text) if isinstance(text, str) else text
    return cell if isinstance(cell, str) else str(cell)


def _constrain(field, value: Any) -> None:
    c = field.constraints
    if isinstance(value, str):
        if c.get("max_length") and len(value) > c["max_length"]:
            raise _Unreadable("INVALID_VALUE", f"At most {c['max_length']} characters")
        if c.get("min_length") and len(value) < c["min_length"]:
            raise _Unreadable("INVALID_VALUE", f"At least {c['min_length']} characters")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if c.get("min_value") is not None and value < c["min_value"]:
            raise _Unreadable("INVALID_VALUE", f"At least {c['min_value']}")
        if c.get("max_value") is not None and value > c["max_value"]:
            raise _Unreadable("INVALID_VALUE", f"At most {c['max_value']}")


# -- the import ---------------------------------------------------------------


def run(ops, schema: ModelSchema, user, raw: bytes | None, filename: str, *,
        dry_run: bool = False, mode: str = "all") -> tuple[int, dict]:
    """Returns (status, report). Raises ImportRefused when the file cannot be used."""
    if mode not in MODES:
        raise ImportRefused("INVALID_PARAMETER", "mode must be all or partial")
    if raw is None:
        raise ImportRefused("FILE_MISSING", "Send the file in a multipart part named file")
    if len(raw) > MAX_BYTES:
        raise ImportRefused("FILE_TOO_LARGE", f"A file may weigh at most {MAX_BYTES // (1024 * 1024)} MiB", 413)
    allowed = {f.name: f for f in columns(schema)}
    header, rows = _read(raw, filename, allowed, schema.import_max_rows)

    errors: list[dict] = []
    ready: list[tuple[int, dict]] = []
    for number, cells in rows:
        data, problems = {}, []
        for name, cell in zip(header, cells):
            try:
                data[name] = _cell(allowed[name], cell)
            except _Unreadable as e:
                problems.append({"row": number, "column": name, "code": e.code, "message": e.message})
        problems = problems or _refusals(ops, schema, user, number, data)
        errors += problems
        if not problems:
            ready.append((number, data))

    report = {"dryRun": dry_run, "total": len(rows), "imported": 0, "errors": errors}
    if dry_run:
        report["imported"] = 0 if errors and mode == "all" else len(ready)
        return 200, report
    if errors and mode == "all":
        return 422, report

    created: list[dict] = []
    for number, data in ready:
        try:
            created.append(ops.create(schema.name, data, user=user))
        except Exception as e:  # a refusal the checks could not foresee, e.g. a unique key
            errors.append({"row": number, "code": _storage_code(e), "message": "The record could not be stored"})
            if mode == "all":
                for record in created:
                    ops.discard(schema.name, record)
                return 422, report
    report["imported"] = len(created)
    return 200, report


def handle(ops, schema: ModelSchema, user, raw: bytes | None, filename: str, args) -> tuple[int, bytes, str]:
    """One import request: its query arguments in, the status, body and content type of the answer out."""
    kind = str(args.get("report", "json")).lower()
    if kind not in ("json", "csv"):
        raise ImportRefused("INVALID_PARAMETER", "report must be json or csv")
    status, report = run(
        ops, schema, user, raw, filename,
        dry_run=str(args.get("dryRun", "false")).lower() == "true", mode=str(args.get("mode", "all")).lower(),
    )
    if kind == "csv":
        return status, report_csv(report), "text/csv"
    return status, json.dumps(report).encode(), "application/json"


def _refusals(ops, schema, user, number: int, data: dict) -> list[dict]:
    try:
        ops.check_create(schema.name, data, user=user)
    except FlashAPIError as e:
        if e.code == "ACCESS_DENIED":
            raise
        details = e.extra.get("details", []) if e.code == "VALIDATION_FAILED" else []
        if details:
            return [{"row": number, "column": d["field"], "code": "VALIDATION_FAILED", "message": d["message"]} for d in details]
        return [{"row": number, "code": "VALIDATION_FAILED" if e.code == "VALIDATION_FAILED" else "INVALID_VALUE", "message": e.message}]
    return []


def _storage_code(error: Exception) -> str:
    if isinstance(error, FlashAPIError):
        return error.code
    return "DUPLICATE_VALUE" if "unique" in str(error).lower() or "integrity" in type(error).__name__.lower() else "INTERNAL_ERROR"


def report_csv(report: dict) -> bytes:
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow(["row", "column", "code", "message"])
    for e in report["errors"]:
        writer.writerow([e["row"], e.get("column", ""), e["code"], e["message"]])
    return b"\xef\xbb\xbf" + out.getvalue().encode("utf-8")
