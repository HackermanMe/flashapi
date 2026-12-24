# Import

Let users fill a table from a spreadsheet. Each row goes through the same path as a normal create: your access rules, the tenant and owner of the caller, validation, audit, webhooks and events. Off by default.

```python
Model(Product, importable=True, import_max_rows=5000)   # 10000 rows by default
```

FastAPI needs `python-multipart` (`pip install flashapi[fastapi]` brings it). XLSX files need `openpyxl`.

## Routes

| Method | Route | What it does |
|--------|-------|--------------|
| `GET` | `/api/products/import/template?format=csv\|xlsx` | An empty file with the right columns |
| `POST` | `/api/products/import` | Import the file sent in the multipart part named `file` |

Both need the `create` permission of the entity. On Django the paths end with a slash.

```bash
curl -F file=@products.csv "https://example.com/api/products/import?dryRun=true"
```

| Parameter | Values | Default | Meaning |
|-----------|--------|---------|---------|
| `dryRun` | `true`, `false` | `false` | Check every row, write nothing |
| `mode` | `all`, `partial` | `all` | `all`: one bad row refuses the whole file. `partial`: keep the valid rows |
| `report` | `json`, `csv` | `json` | Format of the answer |

## The file

- The first row holds field names, in any order. An unknown, repeated or unnamed column refuses the file.
- Not importable: `id`, read-only and generated fields, the tenant, owner and current-user fields, `deleted_at`, binary fields. They are filled by the server.
- An empty cell is null. To keep a default, remove the column.
- Dates and times are ISO (`2026-01-31`, `2026-01-31T10:00:00`, `10:00`). Booleans are `true`, `false`, `1` or `0`.
- A foreign key is a column with its field name (`team_id`) holding the id of the target.
- CSV is UTF-8. The separator (comma, semicolon or tab) is read from the header line, so the template and the export open as is in a spreadsheet.
- A blank row is skipped. Length and range limits of the field apply.

## The answer

```json
{
  "dryRun": false,
  "total": 3,
  "imported": 0,
  "errors": [
    {"row": 3, "column": "qty", "code": "INVALID_NUMBER", "message": "Cannot read 'many'"}
  ]
}
```

`row` is the row number in the spreadsheet, the header being row 1. Values that cannot be read are reported first, then the rules of a create (`VALIDATION_FAILED` for a missing required field, `INVALID_VALUE` for an unknown reference).

| Status | Meaning |
|--------|---------|
| 200 | Imported, or dry run finished (it may list errors) |
| 400 | Unusable file: `FILE_MISSING`, `FILE_NOT_UTF8`, `FILE_UNREADABLE`, `HEADER_MISSING`, `UNKNOWN_COLUMN`, `DUPLICATE_COLUMN`, `UNNAMED_COLUMN`. The answer is a problem document, see [errors](errors.md) |
| 413 | More rows than `import_max_rows` (`TOO_MANY_ROWS`), or a file over 10 MiB (`FILE_TOO_LARGE`) |
| 422 | `mode=all` and at least one row in error: nothing was written |

Cell codes: `INVALID_NUMBER`, `INVALID_BOOLEAN`, `INVALID_DATE`, `INVALID_TIME`, `INVALID_DATE_TIME`, `INVALID_VALUE`, `VALIDATION_FAILED`, `DUPLICATE_VALUE`, `REFERENCE_CONFLICT`, `INTERNAL_ERROR`.

## What a dry run and `mode=all` do

Storages have no transaction shared across rows, so FlashAPI does not roll back. Instead:

- **A dry run** checks every row against every rule of a create (types, limits, required fields, references, scope) and writes nothing. It cannot foresee a refusal only the database knows, such as a unique key.
- **`mode=all`** checks the whole file first and writes only if it is clean. If the database still refuses a row while writing, the rows created so far are deleted and the answer is 422. Their audit entries, webhooks and events have already been sent.

From your own code, `FlashOperations.check_create(entity, data, user=...)` runs the checks of a create without writing.
