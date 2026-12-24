# Custom Logic & Coexistence

[Back to main README](../README.md)

---

## Table of Contents

- [Core Principle](#core-principle)
- [Custom routes in Swagger docs](#custom-routes-in-swagger-docs)
  - [FastAPI](#custom-routes-fastapi)
  - [Django](#custom-routes-django)
  - [Flask](#custom-routes-flask)
- [What FlashAPI does NOT do](#what-flashapi-does-not-do)
- [Hooks: your code around every write](#hooks-your-code-around-every-write)
- [Writing from your own code: FlashOperations](#writing-from-your-own-code-flashoperations)
- [Adding custom endpoints (Django)](#adding-custom-endpoints-django)
- [Adding custom endpoints (FastAPI)](#adding-custom-endpoints-fastapi)
- [Adding custom endpoints (Flask)](#adding-custom-endpoints-flask)
- [When to use FlashAPI vs custom logic](#when-to-use-flashapi-vs-custom-logic)
- [Real-world patterns](#real-world-patterns)

---

## Core Principle

**FlashAPI generates additional routes. It does not modify, override, or interfere with anything else in your project.**

Think of FlashAPI like a colleague who writes all the boring CRUD code for you. Your existing code stays untouched. You can always add more routes alongside FlashAPI's generated routes.

---

## Custom routes in Swagger docs

Your custom endpoints appear **in the same Swagger documentation** as FlashAPI's auto-generated CRUD. Just add `@api_doc()` on your view - FlashAPI discovers them automatically. Like `drf-spectacular`, but simpler.

### Custom routes (FastAPI)

Use `@flash.get()`, `@flash.post()`, etc. - same as `@app.get()` but appears in Swagger:

```python
from fastapi import Request
from flashapi.fastapi import FlashAPI
from models import Base, Plat, Commande, Client

flash = FlashAPI(models=[Plat, Commande, Client], engine=engine)
app = flash.app

@flash.get("/stats/revenue", tag="Statistics", summary="Get total revenue")
async def revenue():
    return {"revenue": 42000, "currency": "EUR"}

@flash.post("/checkout", tag="Business Logic", summary="Process checkout")
async def checkout(request: Request):
    body = await request.json()
    return {"order_id": 1, "status": "confirmed"}

@flash.get("/reports/bestsellers", tag="Reports", summary="Top selling dishes")
async def bestsellers(limit: int = 10):
    return {"top": [...]}
```

### Custom routes (Django)

Just add `@api_doc()` on your views. FlashAPI auto-discovers them:

```python
# views.py
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from flashapi import api_doc
import json

@api_doc(tag="Commandes", summary="Passer une commande", methods=["post"],
         body={"client_id": "int", "table_id": "int", "plats": "array"},
         body_required=["client_id", "table_id", "plats"])
@csrf_exempt
@require_POST
def checkout(request):
    body = json.loads(request.body)
    # your business logic...
    return JsonResponse({"commande_id": 1, "statut": "en_preparation"}, status=201)

@api_doc(tag="Statistiques", summary="Chiffre d'affaires", params={"date": "string"})
def chiffre_affaires(request):
    jour = request.GET.get("date")
    # your logic...
    return JsonResponse({"date": jour, "chiffre_affaires": 15000})

@api_doc(tag="Rapports", summary="Plats les plus vendus", params={"limit": "int"})
def bestsellers(request):
    return JsonResponse({"top": [...]})
```

```python
# urls.py
from django.urls import path, include
from flashapi.django import generate_urls
from myapp.models import Plat, Commande, Client
from myapp import views

# Your custom URL patterns
custom_views = [
    path("checkout/", views.checkout),
    path("stats/chiffre-affaires/", views.chiffre_affaires),
    path("reports/bestsellers/", views.bestsellers),
]

urlpatterns = [
    path("api/", include(
        generate_urls(models=[Plat, Commande, Client], extra_views=custom_views)
    )),
    # Register custom views for actual routing (extra_views only adds them to Swagger)
    path("api/checkout/", views.checkout),
    path("api/stats/chiffre-affaires/", views.chiffre_affaires),
    path("api/reports/bestsellers/", views.bestsellers),
]
```

That's it. `@api_doc` on the view + pass `extra_views` to `generate_urls()` for Swagger documentation, and register the same paths in `urlpatterns` for actual routing.

#### Path parameters

Django URL parameters (`<int:id>`, `<str:slug>`, etc.) are automatically converted to OpenAPI path parameters in Swagger:

```python
# views.py
@api_doc(
    tag="Ingestion",
    summary="Ingest a book from its uploaded PDF",
    methods=["post"],
    params={"book_id": "int"},
    body={"force": "bool"},
    body_required=[],
    response={"status": "string", "total_sentences": "int"},
)
@csrf_exempt
@require_POST
def ingest_view(request, book_id):
    # book_id comes from the URL path
    ...

# urls.py
extra_views = [
    path("books/<int:book_id>/ingest/", views.ingest_view),
]

urlpatterns = [
    path("api/", include(generate_urls(models=[Book], extra_views=extra_views))),
    path("api/books/<int:book_id>/ingest/", views.ingest_view),
]
```

In Swagger, this renders as `/books/{book_id}/ingest/` with `book_id` as a required integer path parameter. The `params` dict in `@api_doc` controls the type shown in Swagger (`"int"` → integer, `"string"` → string, etc.).

### Custom routes (Flask)

Same `@api_doc()` decorator - FlashAPI auto-discovers them from your Flask app:

```python
from flask import Flask, request, jsonify
from flashapi.flask import register_models
from flashapi import api_doc
from models import Plat, Commande, Client

app = Flask(__name__)
register_models(app, models=[Plat, Commande, Client])

@app.route("/checkout", methods=["POST"])
@api_doc(tag="Commandes", summary="Passer une commande",
         body={"client_id": "int", "table_id": "int", "plats": "array"},
         body_required=["client_id", "table_id"])
def checkout():
    body = request.get_json()
    return jsonify({"commande_id": 1}), 201

@app.route("/stats/revenue")
@api_doc(tag="Statistiques", summary="Chiffre d'affaires", params={"date": "string"})
def revenue():
    return jsonify({"revenue": 42000})
```

No extra configuration needed. FlashAPI scans the Flask app and finds all `@api_doc` views.

### @api_doc reference

```python
from flashapi import api_doc

@api_doc(
    tag="Business Logic",           # Group in Swagger UI
    summary="Process checkout",     # One-line description
    methods=["post"],               # HTTP methods (auto-detected if omitted)
    body={                          # Request body fields (for POST/PUT/PATCH)
        "client_id": "int",
        "table_id": "int",
        "notes": "string",
    },
    body_required=["client_id"],    # Required fields in body
    params={                        # Query parameters
        "limit": "int",
        "date": "string",
    },
    response={                      # Response schema (optional, raw OpenAPI)
        "type": "object",
        "properties": {"id": {"type": "integer"}}
    },
)
def my_view(request):
    ...
```

Available types for `body` and `params`: `str`, `int`, `float`, `bool`, `array`, `object`

---

## What FlashAPI does NOT do

| Action | Does FlashAPI do it? |
|--------|---------------------|
| Modify your model classes | No |
| Create or alter database migrations | No |
| Override existing routes | No |
| Monkey-patch your framework | No |
| Add middleware automatically | No |
| Create hidden database tables | No (except auto SQLite for Pydantic/dataclass) |
| Interfere with your ORM queries | No |
| Touch your existing views/controllers | No |

---

## Hooks: your code around every write

To compute a value, refuse a write or tell someone about it, you do not need a route of your own:

```python
from flashapi import FlashAPIError, Hooks

hooks = Hooks()

@hooks.before("create", Product)
def slug(change):
    change.data["slug"] = slugify(change.data["name"])

@hooks.before("update", Order)
def frozen(change):
    if change.record["status"] == "SHIPPED":
        raise FlashAPIError("VALIDATION_FAILED", "This order has left")

@hooks.after("create", Order)
def confirm(change):
    send_mail(change.record["email"], "Thank you")

FlashAPI([Product, Order], engine=engine, hooks=hooks)     # FastAPI
register_models(app, [Product, Order], hooks=hooks)        # Flask
generate_urls([Product, Order], hooks=hooks)               # Django
```

They run for every write: the generated routes, bulk requests, imports, AI agents and `FlashOperations`. The actions are `create`, `update` and `delete`. Without a model, a hook is for all of them.

| `change.` | |
|-----------|---|
| `action`, `entity` | `"create"`, and the name of the model |
| `user` | The caller, as your `AuthBackend` gives it. `None` in a job |
| `data` | What will be written. A `before` hook may change it, any field included |
| `record` | The record: as it is now in `before` (`None` for a create), as it was written in `after` |
| `old` | In `after`, the record before the update |
| `dry_run` | The caller only asks whether the write would be accepted |

- **Before** runs ahead of the checks: a hook may fill a required field, and what it writes is checked too. On FastAPI, the required fields of the body are checked first. Raise `FlashAPIError` to refuse, with `details=[{"field": "email", "message": "..."}]` to point at a field.
- **A `before` hook can run more than once for one write**: an import first checks every row, an agent may ask for a dry run. Do nothing in it that cannot be repeated, send mails in `after`.
- **After** runs once the write is stored. It cannot be undone, so an error there goes to the log and the caller still gets a success. It runs before the answer is sent: hand long work to your job queue.
- Hooks are normal functions, not `async`.

## Writing from your own code: FlashOperations

A custom route that writes straight to the database skips everything FlashAPI does around a write. Write through `FlashOperations` and you keep it: audit trail, webhooks, real-time events, cache eviction, soft delete, and the tenant or owner scope of the caller.

```python
flash = FlashAPI(models=[Order, Product], engine=engine)
ops = flash.operations                    # Flask: the value returned by register_models()
                                          # Django: from flashapi.django import get_operations

@flash.post("/checkout")
async def checkout(request: Request):
    user = auth.authenticate(request)
    order = ops.create(
        Order, await request.json(),
        user=user,                        # the scope of this caller
        set={"status": "PENDING"},        # what clients may not send
    )
    return {"id": order["id"]}
```

| Method | Returns |
|--------|---------|
| `ops.list(Model, user=, page=, size=, filters=, sort=, search=, deleted=)` | `Page(items, total, page, size)` |
| `ops.find(Model, id, user=)` | the record, or `None` |
| `ops.create(Model, data, user=, set=)` | the new record |
| `ops.update(Model, id, data, user=, set=)` | the updated record |
| `ops.delete(Model, id, user=)` / `ops.restore(Model, id, user=)` | nothing |
| `ops.stats(Model, user=, group_by=, metrics=, filters=, search=, sort=, size=)` | counts, sums and averages ([Figures](features.md#figures)) |
| `ops.history(Model, id, user=)` | the audit entries |
| `ops.check_create(Model, data, user=)`, `ops.check_update(Model, id, data, user=)` | the same refusals as the write, and nothing is written |

- **Who is the caller.** Pass `user=` on a route: the model's tenant or owner scope applies, and the audit trail names the user. Leave it out in a job: nothing is restricted.
- **Permissions are yours.** `FlashOperations` does not check `access=`. On a route, decide who may call it.
- **What `data` may contain.** The same as a request body: read-only and hidden fields are ignored. Put what only your code may write in `set`.
- **Errors.** A refusal raises `FlashAPIError` with a stable `code` (`NOT_FOUND`, `UNKNOWN_REFERENCE`, `VALIDATION_FAILED`, `DUPLICATE_VALUE`, `ACCESS_DENIED`). Raised out of a FastAPI or Flask route, it becomes a [problem document](errors.md). On Django, add `flashapi.adapters.django.FlashAPIErrorMiddleware` to `MIDDLEWARE`.
- **Real-time events** are sent to the WebSocket subscribers allowed to see the record, as for a generated route.

## A route of your own with the rules of a model

A custom route knows nothing about your models. Give it `entity` and `operation` and it gets what the generated routes get:

```python
# FastAPI
@flash.post("/orders/{id}/ship", entity=Order, operation="ship")
async def ship(id: int, request: Request):
    return flash.operations.update(Order, id, {}, user=request.state.flash_user, set={"status": "SHIPPED"})

# Flask                                      # Django
@app.post("/orders/<int:id>/ship")           @csrf_exempt
@ops.route(Order, "ship")                    @ops.route(Order, "ship")
def ship(id):                                def ship(request, id):
    return ops.update(Order, id, {},             return ops.update(Order, id, {}, user=request.flash_user,
        user=g.flash_user,                           set={"status": "SHIPPED"})
        set={"status": "SHIPPED"})
```

Before your function runs, FlashAPI:

- checks the permission of `operation` in the model's `access=`. It can be an operation the model does not generate (`"ship"`): put it in the `access` dict, `access={"update": "staff", "ship": "admin"}`;
- finds the tenant or owner scope of the caller, and hands the caller to you as `request.state.flash_user` (FastAPI), `g.flash_user` (Flask) or `request.flash_user` (Django);
- for `update` and `delete`, checks that the record named by the path variable `id` is in the caller's scope, else answers `404`. Use `id="orderId"` for another name, or `id=""` when the route changes no record in particular: your function must then check the owner itself. An owner-scoped route that has no `{id}` to check stops the application at startup (FastAPI) or answers `500` (Flask and Django).

What it answers:

- A refusal is a [problem document](errors.md), with the right `code` (`AUTHENTICATION_REQUIRED`, `ACCESS_DENIED`, `NOT_FOUND`).
- The generated routes (create, update, delete, restore and the bulk routes) call these same operations. What you do from your own code is checked, traced and announced exactly as what a client does.
- A record returned by `FlashOperations` (alone, in a list or in a `Page`) is shown as the generated routes show it, without its hidden and write-only fields. Anything else you return, a dict of your own for instance, is sent as it is.

The rate limit of the application already covers these routes. A route without `entity` is left alone, as before.

## Adding custom endpoints (Django)

```python
# urls.py
from django.urls import path, include
from flashapi.django import generate_urls
from myapp.models import Product, Cart, CartItem, Order, Customer
from myapp import views

urlpatterns = [
    path("admin/", admin.site.urls),

    # === FlashAPI: automatic CRUD for all these models ===
    path("api/", include(generate_urls(
        models=[Product, Cart, CartItem, Order, Customer]
    ))),

    # === Your custom business logic endpoints ===
    path("api/cart/add/", views.add_to_cart),
    path("api/cart/remove/", views.remove_from_cart),
    path("api/cart/clear/", views.clear_cart),
    path("api/checkout/", views.checkout),
    path("api/checkout/confirm/", views.confirm_payment),
    path("api/reports/sales/", views.sales_report),
    path("api/reports/inventory/", views.inventory_report),
    path("api/webhooks/stripe/", views.stripe_webhook),
    path("api/notifications/send/", views.send_notification),
]
```

```python
# views.py
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
import json

@csrf_exempt
def add_to_cart(request):
    """Custom logic: validate stock, apply discounts, update totals."""
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    body = json.loads(request.body)
    product_id = body["product_id"]
    quantity = body.get("quantity", 1)

    # Your business logic
    product = Product.objects.get(id=product_id)

    if product.stock < quantity:
        return JsonResponse({"error": "Insufficient stock"}, status=400)

    cart, _ = Cart.objects.get_or_create(user_id=request.user.id)
    item, created = CartItem.objects.get_or_create(cart=cart, product=product)
    item.quantity = item.quantity + quantity if not created else quantity
    item.save()

    # Update cart total
    cart.total = sum(i.product.price * i.quantity for i in cart.items.all())
    cart.save()

    return JsonResponse({
        "data": {
            "message": "Added to cart",
            "cart_total": float(cart.total),
            "items_count": cart.items.count(),
        }
    })


@csrf_exempt
def checkout(request):
    """Custom logic: create order, process payment, send email."""
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)

    cart = Cart.objects.get(user_id=request.user.id)

    if cart.items.count() == 0:
        return JsonResponse({"error": "Cart is empty"}, status=400)

    # Create order
    order = Order.objects.create(
        customer_id=request.user.id,
        total=cart.total,
        status="pending",
    )

    # Move cart items to order lines
    for item in cart.items.all():
        OrderLine.objects.create(
            order=order,
            product=item.product,
            quantity=item.quantity,
            unit_price=item.product.price,
        )

    # Clear cart
    cart.items.all().delete()
    cart.total = 0
    cart.save()

    # Process payment, send confirmation email, etc.
    # ...

    return JsonResponse({
        "data": {"order_id": order.id, "status": "confirmed", "total": float(order.total)}
    }, status=201)
```

---

## Adding custom endpoints (FastAPI)

```python
# main.py
from fastapi import FastAPI, Request, HTTPException
from flashapi.fastapi import FlashAPI
from flashapi import Model
from models import Product, Cart, CartItem, Order, Customer

# FlashAPI handles all standard CRUD
flash = FlashAPI(
    models=[Product, Cart, CartItem, Order, Customer],
    database="shop.db",
)
app = flash.app

# === Your custom business logic on the same app ===

@app.post("/cart/add", tags=["Business Logic"])
async def add_to_cart(request: Request):
    body = await request.json()
    product_id = body["product_id"]
    quantity = body.get("quantity", 1)

    # Verify product exists and has stock
    product = flash.operations.find("products", product_id)
    if not product:
        raise HTTPException(404, "Product not found")
    if not product.get("in_stock"):
        raise HTTPException(400, "Product out of stock")

    # Add to cart (your logic)
    cart_item = flash.operations.create("cartitems", {
        "cart_id": body["cart_id"],
        "product_id": product_id,
        "quantity": quantity,
    })

    return {"message": "Added to cart", "item": cart_item}


@app.post("/checkout", tags=["Business Logic"])
async def checkout(request: Request):
    body = await request.json()
    cart_id = body["cart_id"]

    # Get all items in cart
    cart_items = flash.operations.list("cartitems", filters={"cart_id": cart_id}, size=100).items

    if not cart_items:
        raise HTTPException(400, "Cart is empty")

    # Calculate total
    total = 0
    for item in cart_items:
        product = flash.operations.find("products", item["product_id"])
        total += product["price"] * item["quantity"]

    # Create order
    order = flash.operations.create("orders", {
        "customer_id": body["customer_id"],
        "total": total,
        "status": "confirmed",
    })

    # Clear cart
    for item in cart_items:
        flash.operations.delete("cartitems", item["id"])

    return {"order_id": order["id"], "total": total, "status": "confirmed"}


@app.get("/reports/bestsellers", tags=["Reports"])
async def bestsellers():
    # Custom aggregation logic
    orders = flash.operations.list("orders", sort="total,desc", size=100).items
    # ... your analytics logic ...
    return {"top_products": [...]}
```

---

## Adding custom endpoints (Flask)

```python
# app.py
from flask import Flask, request, jsonify
from flashapi.flask import register_models
from models import Product, Cart, CartItem, Order

app = Flask(__name__)
register_models(app, models=[Product, Cart, CartItem, Order])

@app.route("/cart/add", methods=["POST"])
def add_to_cart():
    body = request.get_json()
    # Your business logic...
    return jsonify({"message": "Added to cart"})

@app.route("/checkout", methods=["POST"])
def checkout():
    body = request.get_json()
    # Order creation, payment, email...
    return jsonify({"order_id": 42, "status": "confirmed"}), 201

@app.route("/reports/revenue")
def revenue_report():
    # Custom aggregation
    return jsonify({"revenue": 150000, "period": "2024-Q1"})
```

---

## When to use FlashAPI vs custom logic

| Need | Use | Why |
|------|-----|-----|
| List products | FlashAPI | Standard CRUD |
| Get product by ID | FlashAPI | Standard CRUD |
| Create/update a product | FlashAPI | Standard CRUD |
| Delete a product | FlashAPI | Standard CRUD |
| Add product to cart | Custom endpoint | Multi-step logic: check stock, calculate price, update cart |
| Checkout / payment | Custom endpoint | Multi-model transaction, payment gateway, emails |
| User registration | Custom endpoint | Password hashing, email verification, token generation |
| Password reset | Custom endpoint | Token generation, email sending |
| File upload with processing | Custom endpoint | Resize images, generate thumbnails, virus scan |
| Dashboard statistics | Custom endpoint | Aggregations, JOINs, complex queries |
| Webhook receiver | Custom endpoint | External service integration |
| Search with ranking/scoring | Custom endpoint | Complex search beyond simple text match |
| Send notifications | FlashAPI + a [hook](#hooks-your-code-around-every-write) | It follows a write |
| Compute or check a field | FlashAPI + a [hook](#hooks-your-code-around-every-write) | It comes before a write |
| Admin approve/reject | Custom endpoint | State machine with validation rules |
| CRUD for a simple settings table | FlashAPI | Standard CRUD |
| CRUD for reference data (categories, tags) | FlashAPI | Standard CRUD |
| Read-only public catalog | FlashAPI + `readonly=True` | Standard read |

**Rule of thumb:** If you're just reading/writing a single row in one table, FlashAPI handles it. If there are multiple steps, side effects, or multiple tables involved, write your own endpoint.

---

## Real-world patterns

### Pattern: FlashAPI for admin panel, custom for user-facing

```python
# FlashAPI for internal/admin CRUD (protected by admin middleware)
path("admin-api/", include(generate_urls(models=[Product, Order, Customer, Inventory])))

# Custom endpoints for the user-facing app
path("api/shop/", shop_views.product_list),      # Custom filtering, scoring
path("api/cart/", cart_views.cart_operations),    # Business logic
path("api/account/", account_views.profile),     # User-specific logic
```

### Pattern: FlashAPI for read, custom for write

```python
# FlashAPI: read-only access to all models
path("api/", include(generate_urls(models=[
    Model(Product, readonly=True),
    Model(Order, readonly=True),
    Model(Customer, readonly=True),
])))

# Custom: all writes go through validated business logic
path("api/products/create/", views.create_product),    # With image processing
path("api/orders/place/", views.place_order),          # With payment
```

### Pattern: Full FlashAPI + a few custom endpoints

```python
# FlashAPI handles 90% of the work
path("api/", include(generate_urls(models=[
    Category, Product, Customer, Order, OrderLine, Review,
    Model(Payment, exclude=["delete"]),
])))

# You only write the 10% that needs custom logic
path("api/checkout/", views.checkout),
path("api/reviews/moderate/", views.moderate_review),
```

---

## Related Docs

- [Integration Guide](integration.md)
- [Authentication & Permissions](authentication.md)
- [Customization](customization.md)
- [Full Examples](examples.md)
