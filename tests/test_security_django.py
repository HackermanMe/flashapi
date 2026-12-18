"""The same access rules on the Django adapter."""

import pytest

django = pytest.importorskip("django")

from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=[],
        ROOT_URLCONF=__name__,
        ALLOWED_HOSTS=["*"],
        USE_TZ=True,
    )
    django.setup()

from django.db import connection, models
from django.test import Client
from django.urls import include, path
from django.views.decorators.csrf import csrf_exempt

from flashapi import Model
from flashapi.adapters.django import FlashAPIRateLimitMiddleware, generate_urls, get_operations
from flashapi.features.auth import AuthBackend
from flashapi.features.health import get_health_check


class Note(models.Model):
    text = models.CharField(max_length=50)
    tenant = models.CharField(max_length=50, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        app_label = "security"


class Auth(AuthBackend):
    def authenticate(self, request):
        return request.headers.get("x-user")

    def get_role(self, user):
        return "admin" if user.startswith("root@") else "authenticated"

    def get_tenant_id(self, user):
        return user.split("@")[1] or None


_urls = generate_urls(
    [Model(Note, access={"read": "authenticated", "update": "authenticated", "touch": "admin"},
           scope="tenant", tenant_field="tenant", soft_delete=True, cache=True)],
    auth_backend=Auth(),
    idempotency=True,
)


@csrf_exempt
@get_operations().route(Note, "touch")
def touch(request, note_id):
    note = get_operations().update(Note, note_id, {}, user=request.flash_user, set={"text": "touched"})
    return note  # a record: shown without its hidden fields


urlpatterns = [path("api/", include(_urls)), path("touch/<int:note_id>/", touch)]
get_health_check()._checks.pop("database", None)  # a global registry: keep it out of the other tests

A = {"x-user": "ann@acme"}
B = {"x-user": "bob@globex"}


@pytest.fixture
def api(request):
    blocker = request.getfixturevalue("django_db_blocker") if request.config.pluginmanager.hasplugin("django") else None
    if blocker:
        blocker.unblock()
    with connection.schema_editor() as editor:
        editor.create_model(Note)
    client = Client()
    created = client.post("/api/notes/", {"text": "t"}, content_type="application/json", headers=A)
    assert created.status_code == 201
    yield client, created.json()["data"]["id"]
    with connection.schema_editor() as editor:
        editor.delete_model(Note)
    if blocker:
        blocker.restore()


def test_update_cannot_move_a_record_to_another_tenant(api):
    client, note = api
    client.put(f"/api/notes/{note}/", {"tenant": "globex"}, content_type="application/json", headers=A)
    client.put("/api/notes/bulk/", [{"id": note, "tenant": "globex"}], content_type="application/json", headers=A)
    assert client.get(f"/api/notes/{note}/", headers=B).status_code == 404
    assert client.get(f"/api/notes/{note}/", headers=A).status_code == 200


def test_history_and_restore_stay_in_the_tenant(api):
    client, note = api
    assert client.get(f"/api/notes/{note}/history/", headers=B).status_code == 404
    assert client.delete(f"/api/notes/{note}/", headers=A).status_code == 204
    assert client.post(f"/api/notes/{note}/restore/", headers=B).status_code == 404
    assert client.post(f"/api/notes/{note}/restore/", headers=A).status_code == 204


def test_dashboard_and_bulk_limits(api):
    client, _ = api
    assert client.get("/api/dashboard/metrics.json").status_code == 401
    assert client.get("/api/dashboard/metrics.json", headers=A).status_code == 403
    many = [{"text": "x"}] * 1001
    assert client.post("/api/notes/bulk/", many, content_type="application/json", headers=A).status_code == 413
    assert client.get("/api/notes/", headers={"x-user": "eve@"}).status_code == 403


def test_the_rate_limit_ignores_a_forged_address():
    class Request:
        META = {"HTTP_X_FORWARDED_FOR": "1.2.3.4", "REMOTE_ADDR": "10.0.0.1"}

    assert FlashAPIRateLimitMiddleware(None)._get_client_ip(Request()) == "10.0.0.1"


def test_another_site_cannot_write_with_the_cookie_of_a_user(api):
    client, note = api
    client.cookies["sessionid"] = "1"
    forged = {**A, "origin": "https://evil.example"}
    assert client.delete(f"/api/notes/{note}/", headers=forged).status_code == 403
    own = {**A, "origin": "http://testserver", "host": "testserver"}
    assert client.delete(f"/api/notes/{note}/", headers=own).status_code == 204


def test_bulk_writes_are_audited(api):
    client, note = api
    body = [{"id": note, "text": "u"}]
    client.put("/api/notes/bulk/", body, content_type="application/json", headers=A)
    client.delete("/api/notes/bulk/", [note], content_type="application/json", headers=A)
    history = client.get(f"/api/notes/{note}/history/", headers=A).json()["data"]
    assert [entry["action"] for entry in history][-2:] == ["UPDATE", "DELETE"]


def test_reads_are_cached_until_a_write(api):
    client, note = api
    url = f"/api/notes/{note}/"
    assert client.get(url, headers=A).json()["data"]["text"] == "t"
    Note.objects.filter(pk=note).update(text="direct")
    assert client.get(url, headers=A).json()["data"]["text"] == "t"
    assert client.get(url, headers=B).status_code == 404
    client.put(url, {"text": "u"}, content_type="application/json", headers=A)
    assert client.get(url, headers=A).json()["data"]["text"] == "u"


def test_a_repeated_write_is_executed_once(api):
    client, _ = api
    headers = {**A, "Idempotency-Key": "django-adapter-key"}
    before = Note.objects.count()
    responses = [
        client.post("/api/notes/", {"text": "i"}, content_type="application/json", headers=headers)
        for _ in range(2)
    ]
    assert [r.status_code for r in responses] == [201, 201]
    assert responses[1].headers["Idempotency-Replay"] == "true"
    assert Note.objects.count() == before + 1


def test_the_django_middleware_reads_the_key_and_keeps_senders_apart():
    from django.http import JsonResponse
    from django.test import RequestFactory

    from flashapi.features.idempotency import DjangoIdempotencyMiddleware

    calls = []

    def view(request):
        calls.append(1)
        return JsonResponse({"call": len(calls)}, status=201)

    middleware = DjangoIdempotencyMiddleware(view)

    def post(token):
        headers = {"Idempotency-Key": "middleware-key", "Authorization": token}
        return middleware(RequestFactory().post("/x", "{}", "application/json", headers=headers))

    assert post("ann").content == post("ann").content
    assert post("bob").content != post("ann").content
    assert len(calls) == 2


def test_errors_are_problem_documents(api):
    client, _ = api
    response = client.get("/api/notes/999/", headers=A)
    body = response.json()
    assert response["Content-Type"] == "application/problem+json"
    assert (body["code"], body["status"], body["instance"]) == ("NOT_FOUND", 404, "/api/notes/999/")
    refused = client.post("/api/notes/", {}, content_type="application/json", headers=A)
    assert (refused.status_code, refused.json()["code"]) == (400, "VALIDATION_FAILED")


def test_operations_write_with_the_traces_of_a_route(api):
    from flashapi import FlashAPIError
    from flashapi.django import get_operations

    ops = get_operations()
    note = ops.create(Note, {"text": "from code"}, user="ann@acme")
    assert note["tenant"] == "acme"
    assert ops.find(Note, note["id"], user="bob@globex") is None
    ops.update(Note, note["id"], {"text": "changed"}, user="ann@acme")
    history = ops.history(Note, note["id"], user="ann@acme")
    assert [entry["action"] for entry in history][-2:] == ["CREATE", "UPDATE"]
    with pytest.raises(FlashAPIError) as refused:
        ops.delete(Note, note["id"], user="bob@globex")
    assert refused.value.code == "NOT_FOUND"


def test_the_django_middleware_turns_an_operations_error_into_a_problem():
    from django.test import RequestFactory

    from flashapi import FlashAPIError
    from flashapi.adapters.django import FlashAPIErrorMiddleware

    middleware = FlashAPIErrorMiddleware(lambda request: None)
    request = RequestFactory().get("/boom")
    response = middleware.process_exception(request, FlashAPIError("NOT_FOUND", "Note not found"))
    assert (response.status_code, response["Content-Type"]) == (404, "application/problem+json")
    assert middleware.process_exception(request, ValueError()) is None


def test_a_view_with_the_rules_of_a_model(api):
    client, note = api
    assert client.post(f"/touch/{note}/").json()["code"] == "AUTHENTICATION_REQUIRED"
    assert client.post(f"/touch/{note}/", headers=A).json()["code"] == "ACCESS_DENIED"
    root = {"x-user": "root@acme"}
    done = client.post(f"/touch/{note}/", headers=root)
    assert (done.status_code, done.json()["text"]) == (200, "touched")
