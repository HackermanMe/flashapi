# Customization

[Back to main README](../README.md)

---

## Table of Contents

- [Base Path](#base-path)
- [Model Wrapper](#model-wrapper)
  - [readonly](#readonly)
  - [exclude](#exclude)
  - [only](#only)
  - [plural](#plural)
  - [soft_delete](#soft_delete)
  - [audit](#audit)
  - [lookup_field](#lookup_field)
  - [access](#access)
  - [scope](#scope)
  - [Combining options](#combining-options)
- [Custom Plural Names](#custom-plural-names)
- [Custom Response Format](#custom-response-format)
- [Custom Database Path](#custom-database-path)
- [Feature Toggles](#feature-toggles)
- [Disable Documentation](#disable-documentation)
- [Model Support Details](#model-support-details)

---

## Base Path

All generated routes use a configurable base path. Default is `/api`.

```python
# Default: /api/products, /api/orders, ...
FlashAPI(models=[Product])

# Custom: /v2/products, /v2/orders, ...
FlashAPI(models=[Product], base_path="/v2")

# Another example
FlashAPI(models=[Product], base_path="/custom-prefix")
```

This mirrors Spring Boot's `flashapi.base-path` configuration. All routes (CRUD, bulk, export, dashboard) use this prefix.

---

## Model Wrapper

By default, every model gets full CRUD (list, read, create, update, delete). Use `Model()` to restrict or customize:

```python
from flashapi import Model
```

### readonly

Only allows GET operations (list + read). No create, update, or delete.

```python
Model(Product, readonly=True)
```

Generated endpoints:
```
GET /api/products       ✓
GET /api/products/{id}  ✓
POST /api/products      ✗ (not generated)
PUT /api/products/{id}  ✗ (not generated)
DELETE /api/products/{id} ✗ (not generated)
```

### exclude

Removes specific operations from the default full CRUD:

```python
Model(Order, exclude=["delete"])           # Everything except delete
Model(User, exclude=["delete", "update"])  # Read + create only
```

Available values: `"list"`, `"read"`, `"create"`, `"update"`, `"delete"`

### only

Keeps ONLY the listed operations:

```python
Model(Category, only=["list", "read"])     # Same as readonly
Model(Feedback, only=["create"])           # POST only (write-only)
Model(Log, only=["list"])                  # List only, no detail view
```

### plural

Override the auto-generated plural name used in the URL:

```python
Model(Person, plural="people")             # /api/people instead of /api/persons
Model(EmploiDuTemps, plural="emplois-du-temps")  # Custom French plural
Model(MatrixData, plural="matrix-data")    # Invariable
```

### soft_delete

Controls whether DELETE performs a soft delete (marks as deleted) or a hard delete (removes from DB). Default: `False`.

```python
Model(Product, soft_delete=True)    # DELETE marks as deleted (opt-in)
Model(LogEntry, soft_delete=False)  # DELETE really removes the row (default)
```

When `soft_delete=True`:
- DELETE marks the item as deleted (hidden from list queries)
- `?deleted=true` parameter shows deleted items
- `/restore` endpoint available

When `soft_delete=False` (default):
- No `?deleted=true` parameter
- No `/restore` endpoint
- DELETE permanently removes the record

### audit

Controls whether CRUD operations are recorded in the audit trail. Default: `False`.

```python
Model(Invoice, audit=True)     # Full audit trail (opt-in)
Model(TempData, audit=False)   # No history endpoint, no audit log (default)
```

When `audit=True`:
- `/{id}/history` endpoint generated
- All create/update/delete operations are logged

When `audit=False` (default):
- No `/{id}/history` endpoint generated
- Operations are not logged

### lookup_field

Use a different field (like a UUID) instead of the auto-increment `id` for URL lookups. Default: `"id"`.

```python
Model(User, lookup_field="uuid")      # /api/users/{uuid} instead of /api/users/{id}
Model(Product, lookup_field="slug")   # /api/products/{slug}
```

The field must exist in the model. Example with Pydantic:

```python
import uuid as uuid_mod
from pydantic import BaseModel, Field

class User(BaseModel):
    uuid: str = Field(default_factory=lambda: str(uuid_mod.uuid4()))
    name: str
    email: str

# URLs use UUID: GET /api/users/550e8400-e29b-41d4-a716-446655440000
FlashAPI(models=[Model(User, lookup_field="uuid")])
```

### access

Controls who can access this model's endpoints. See [Authentication docs](authentication.md) for full details.

```python
Model(Product, access="public")          # Anyone (no auth needed)
Model(Order, access="authenticated")     # Any logged-in user
Model(Report, access="staff")            # Staff or higher
Model(Config, access="admin")            # Admin only

# Per-operation access:
Model(Article, access={
    "list": "public",
    "read": "public",
    "create": "authenticated",
    "update": "staff",
    "delete": "admin",
})
```

Without `access` (or `access=None`), the model is public (no authentication required).

### scope

Controls data isolation (multi-tenancy). See [Authentication docs](authentication.md#multi-tenancy-scope) for full details.

```python
Model(Eleve, scope="tenant", tenant_field="ecole_id")    # Tenant isolation
Model(Draft, scope="owner", owner_field="user_id")       # Owner isolation
Model(Note, scope="both", tenant_field="ecole_id", owner_field="enseignant_id")  # Both
```

| Value | Filter applied |
|-------|---------------|
| `None` (default) | No data isolation |
| `"tenant"` | Records filtered by `tenant_field` |
| `"owner"` | Records filtered by `owner_field` |
| `"both"` | Records filtered by both fields |

### Combining options

```python
Model(AuditLog, readonly=True, plural="audit-logs")
Model(Report, only=["list", "read"], plural="reports")
Model(Session, soft_delete=False, audit=False)  # Ephemeral data
Model(Article, lookup_field="slug", audit=True)  # URL by slug, with audit
Model(Order, access="authenticated", scope="owner", owner_field="user_id")  # Auth + isolation
Model(Eleve, soft_delete=True, audit=True, access="staff", scope="tenant", tenant_field="ecole_id")
```

**Note:** `readonly=True` and `only=[...]` are mutually exclusive — use one or the other.

---

## Custom Plural Names

FlashAPI auto-pluralizes model names with rules for both English and French:

### Automatic rules

| Pattern | Rule | Example |
|---------|------|---------|
| Default | +s | book → books, user → users |
| -ss, -sh, -ch | +es | class → classes, dish → dishes |
| consonant + y | -ies | category → categories, city → cities |
| -eau, -au, -eu | +x | niveau → niveaux, jeu → jeux |
| -al | -aux | animal → animaux, journal → journaux |
| -s, -x, -z | invariable | temps → temps, voix → voix, nez → nez |

### Built-in irregulars

```
person → people       child → children      mouse → mice
man → men             woman → women         tooth → teeth
foot → feet           leaf → leaves         wolf → wolves
knife → knives        index → indices       datum → data
bus → buses           box → boxes           travail → travaux
journal → journaux    oeil → yeux
```

### Manual override

When automatic pluralization doesn't work for your case:

```python
Model(Sheep, plural="sheep")
Model(Analysis, plural="analyses")
Model(Curriculum, plural="curricula")
```

---

## Custom Response Format

### Default format

```json
// List response
{
  "data": [...],
  "meta": {
    "page": 0,
    "size": 20,
    "totalElements": 42,
    "totalPages": 3
  }
}

// Single item response
{"data": {"id": 1, "name": "..."}}

// Error response
{"type": "about:blank", "title": "Not Found", "status": 404, "detail": "Not found", "code": "NOT_FOUND", "error": "Not found"}  // application/problem+json, see errors.md
```

### Custom formatter function

The formatter receives the full pre-built response object and can transform it:

```python
def my_formatter(response):
    """
    response: the full response dict (always contains "data", and "meta" for lists)
    """
    if "meta" in response:  # List response
        meta = response["meta"]
        return {
            "results": response["data"],
            "count": meta["totalElements"],
            "next_page": meta["page"] + 1 if meta["page"] < meta["totalPages"] - 1 else None,
        }
    else:  # Single item response
        return {"result": response["data"]}
```

### Using the formatter

```python
# FastAPI
FlashAPI(models=[User, Product], formatter=my_formatter)

# Flask
register_models(app, models=[User, Product], formatter=my_formatter)
```

### DRF-style response format example

```python
def drf_style(response):
    if "meta" in response:
        meta = response["meta"]
        return {
            "count": meta["totalElements"],
            "next": f"?page={meta['page']+1}" if meta["page"] < meta["totalPages"] - 1 else None,
            "previous": f"?page={meta['page']-1}" if meta["page"] > 0 else None,
            "results": response["data"],
        }
    return response["data"]  # Single item returned as-is (no wrapper)
```

---

## Custom Database Path

For **Pydantic** and **dataclass** models only. FlashAPI creates a SQLite database to store data.

```python
# Default: creates "flashapi.db" in current directory
FlashAPI(models=[User, Product])

# Custom path
FlashAPI(models=[User, Product], database="data/my_app.db")
FlashAPI(models=[User, Product], database="/tmp/test.db")
```

**This does NOT apply to:**
- Django models (they use your Django database configured in `settings.py`)
- SQLAlchemy models (they use your SQLAlchemy engine)

---

## Feature Toggles

Features are controlled at two levels:

### Per-entity (via `Model()`)

```python
from flashapi import Model

FlashAPI(models=[
    Model(Product, soft_delete=True, audit=True),        # Explicitly opt-in
    Model(LogEntry, soft_delete=False, audit=False),     # Default behavior
    Model(Article, lookup_field="slug"),                  # URL by slug
    Model(Order, access="authenticated", scope="owner", owner_field="user_id"),
])
```

| Option | Default | Effect when enabled |
|--------|---------|---------------------|
| `soft_delete` | `False` | DELETE marks as deleted (restorable) instead of permanent removal |
| `audit` | `False` | `/history` endpoint generated, mutations logged |
| `lookup_field` | `"id"` | URLs use the specified field instead of PK |
| `access` | `None` (public) | Requires authentication and checks role |
| `scope` | `None` | Filters data by tenant/owner |

### Global (via constructor / function)

These options are available on all three frameworks:

**FastAPI:**
```python
FlashAPI(
    models=[Product, Order],
    webhook_urls=["https://hooks.example.com/api"],
    rate_limit=100,
    rate_window=60,
)
```

**Flask:**
```python
register_models(app, models=[Product, Order],
    engine=db.engine,
    webhook_urls=["https://hooks.example.com/api"],
    rate_limit=100,
    rate_window=60,
)
```

**Django:**
```python
generate_urls(models=[Product, Order],
    webhook_urls=["https://hooks.example.com/api"],
    rate_limit=100,
    rate_window=60,
)
# + add FlashAPIRateLimitMiddleware to MIDDLEWARE in settings.py
```

| Feature | Enabled by | Disabled by |
|---------|-----------|-------------|
| Bulk create | Always on | — |
| Export | Always on | — |
| Dashboard | Always on | — |
| Webhooks | `webhook_urls=["..."]` | Default (empty list) |
| Rate limiting | `rate_limit=100` | Default (None) |
| Interactive docs | `docs=True` (default) | `docs=False` |

---

## Disable Documentation

```python
# FastAPI — disables /docs and /redoc
FlashAPI(models=[User, Product], docs=False)
```

Useful for production if you don't want the API schema publicly accessible.

---

## Model Support Details

### Pydantic models

```python
from pydantic import BaseModel, Field

class Product(BaseModel):
    name: str
    price: float
    in_stock: bool = True
    description: str = ""
    internal_code: str = Field(default="", json_schema_extra={"flash": {"hidden": True}})
```

- `id` field is auto-added (auto-increment integer) — do NOT define it in your Pydantic model
- Default values make fields optional in POST requests
- Validation is handled by Pydantic at the model level
- Field visibility controlled via `json_schema_extra={"flash": {...}}`

### dataclass models

```python
from dataclasses import dataclass, field

@dataclass
class Product:
    name: str
    price: float
    in_stock: bool = True
    secret: str = field(default="", metadata={"hidden": True})
```

- Same behavior as Pydantic: auto `id`, SQLite storage
- Field visibility controlled via `metadata={...}`

### Django models

```python
from django.db import models

class Product(models.Model):
    name = models.CharField(max_length=200)
    price = models.DecimalField(max_digits=10, decimal_places=2)
    category = models.ForeignKey(Category, on_delete=models.CASCADE)
    photo = models.ImageField(upload_to="products/", blank=True, null=True)
```

- Uses your existing Django database and migrations
- ForeignKey fields are exposed as `category_id` (the DB column name)
- ImageField/FileField serialized as string path or `null`
- Decimal serialized as float
- DateTime/Date/Time serialized as ISO 8601 strings

### SQLAlchemy models

```python
from sqlalchemy import Column, Integer, String, Float
from sqlalchemy.ext.declarative import declarative_base

Base = declarative_base()

class Product(Base):
    __tablename__ = "products"
    id = Column(Integer, primary_key=True)
    name = Column(String(200))
    price = Column(Float)
    secret = Column(String, info={"hidden": True})
```

- Uses your SQLAlchemy engine
- Field visibility controlled via `Column(info={...})`

---

## Related Docs

- [Integration Guide](integration.md)
- [Features (all endpoints, pagination, soft delete, export, audit, etc.)](features.md)
- [Relations (nested routes, expand)](relations.md)
- [Authentication & Permissions](authentication.md)
