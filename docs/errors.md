# Errors

Every error FlashAPI sends is a problem document ([RFC 9457](https://www.rfc-editor.org/rfc/rfc9457)), served as `application/problem+json`. It is the same document the Spring version sends.

```json
{
  "type": "about:blank",
  "title": "Not Found",
  "status": 404,
  "detail": "Not found",
  "instance": "/api/products/99",
  "code": "NOT_FOUND",
  "correlationId": "8f14e45fceea467f9a36dedd4bea2543",
  "error": "Not found"
}
```

| Member | Use it to |
|--------|-----------|
| `code` | Decide what to do. Its name never changes |
| `detail` | Show something to the user |
| `details` | Point at the refused fields: `[{"field": "price", "message": "Field required"}]` |
| `correlationId` | Find the request in your logs. It is the `X-Request-Id` (or `X-Correlation-Id`) the caller sent, else a new one |
| `error` | Same text as `detail`, kept for clients written before 0.6. Deprecated |

`RATE_LIMITED` adds `retryAfter`. Your own code can raise the same errors with `FlashAPIError` (see [custom-logic.md](custom-logic.md)). SQL, class names and stack traces are never sent: they go to the server log.

## Codes

| Status | Codes |
|--------|-------|
| 400 | `INVALID_REQUEST`, `MALFORMED_BODY`, `VALIDATION_FAILED`, `INVALID_PARAMETER`, `UNKNOWN_REFERENCE`, `LIST_EXPECTED`, `UNKNOWN_FILTER`, `UNSUPPORTED_SORT`, `INVALID_NUMBER`, `INVALID_DATE`, `INVALID_TIME`, `INVALID_DATE_TIME`, `INVALID_VALUE`, `FORMAT_UNAVAILABLE`, `FEATURE_DISABLED`, `APPROVAL_INVALID`, `IDENTIFIER_REQUIRED` |
| 401 | `AUTHENTICATION_REQUIRED` |
| 403 | `ACCESS_DENIED` |
| 404 | `NOT_FOUND` |
| 405 | `OPERATION_NOT_ALLOWED` |
| 409 | `DUPLICATE_VALUE`, `REFERENCE_CONFLICT`, `DATA_CONFLICT`, `IDEMPOTENCY_IN_PROGRESS`, `CONCURRENT_UPDATE` |
| 413 | `TOO_MANY_ITEMS`, `BODY_TOO_LARGE` |
| 422 | `IDEMPOTENCY_CONFLICT` |
| 429 | `RATE_LIMITED` |
| 500 | `INTERNAL_ERROR` |

`DUPLICATE_VALUE` is a value that must be unique and is taken, with the field in `details` when the database says it. `REFERENCE_CONFLICT` is a record that others still use, or one that points at nothing. `DATA_CONFLICT` is any other refusal of the database: the reason is in the server log.

A record of another tenant is reported as `NOT_FOUND`, never `ACCESS_DENIED`.

## What changed in 0.7

- What the database refuses is a `409`: a duplicate, or the deletion of a record still in use, was a `500`.
- Bulk answers have `errors`, one per refused item. They only had a count.

## What changed in 0.6

- Content type is `application/problem+json`.
- A request that fails validation is a `400` with `VALIDATION_FAILED` and `details` (FastAPI sent its own `422` before). Flask and Django now check required fields too, instead of failing in the database.
- More than 1000 items in a bulk request is a `413` (it was a `400`).
- On FastAPI and Flask, unknown routes, wrong methods and crashes under the API path are problems too. Your own routes keep the framework's errors. On Django, unknown routes are answered by your project.

Clients that read `error` and `status` keep working: both are still in the document.
