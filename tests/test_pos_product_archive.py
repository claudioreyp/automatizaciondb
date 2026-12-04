from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timezone
from threading import Event

import pytest
from fastapi.testclient import TestClient

from app import agent_catalog, api, settings_service
from app.auth import hash_integration_token
from app.database import SessionLocal, engine
from app.models import Branch, IntegrationCredential, Product, ProductVariant, ScheduleShift, ServiceSchedule
from app.schemas import RESTAURANT_AGENT_SCOPES
from test_restaurant_agent_boundary import agent_headers


@pytest.fixture
def sibling(tenant, agent_headers, monkeypatch):
    instant = datetime(2026, 12, 4, 17, tzinfo=timezone.utc)
    monkeypatch.setattr(settings_service, "utcnow", lambda: instant)
    monkeypatch.setattr(agent_catalog, "utcnow", lambda: instant)
    with SessionLocal.begin() as db:
        branch = Branch(business_id=tenant["business_id"], slug="second", name="Segunda sucursal")
        db.add(branch)
        db.flush()
        scope = {"branch_id": branch.id, "business_id": branch.business_id}
        product = Product(**scope, sku="PIZZA", name="Pizza local", price=25)
        schedule = ServiceSchedule(**scope, name="Horario local", kind="primary")
        variant = ProductVariant(product_id=tenant["product_id"], name="Chica", price_delta=0)
        db.add_all([product, schedule, variant])
        db.flush()
        db.add_all([ScheduleShift(schedule_id=schedule.id, day_of_week=day, starts_at=time(0), ends_at=time(0))
                    for day in range(7)])
        token = "test-sibling.agent"
        db.add(IntegrationCredential(**scope, name="Agente local", profile="restaurant_agent",
            token_prefix="test-sibling", token_hash=hash_integration_token(token), scopes=sorted(RESTAURANT_AGENT_SCOPES)))
        return {"branch_id": branch.id, "product_id": product.id, "variant_id": variant.id,
                "headers": {"Authorization": f"Bearer {token}"}}


def agent_menu(client, headers):
    response = client.get("/api/v1/integrations/context/catalog", headers=headers)
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    return response.json()


def pos_products(client, headers, branch_id):
    response = client.get("/api/v1/catalog", headers=headers, params={"branch_id": branch_id})
    assert response.status_code == 200, response.text
    return response.json()["products"]


def test_archive_preserves_the_agents_full_response_for_a_disabled_product(
    client, tenant, auth_headers, agent_headers, sibling,
):
    path = f"/api/v1/catalog/products/{tenant['product_id']}"
    initial = agent_menu(client, agent_headers)
    other = agent_menu(client, sibling["headers"])
    assert [p["id"] for p in initial["products"]] == [tenant["product_id"]]
    assert [p["id"] for p in other["products"]] == [sibling["product_id"]]
    assert initial["products"][0]["available"] and other["products"][0]["available"]

    assert client.patch(path + "/availability", headers=auth_headers, json={"available": False}).status_code == 200
    disabled = agent_menu(client, agent_headers)
    disabled_product, = disabled["products"]
    assert not disabled_product["available"] and not disabled_product["variants"][0]["available"]
    assert pos_products(client, auth_headers, tenant["branch_id"])[0]["available"] is False
    assert agent_menu(client, sibling["headers"]) == other

    assert client.patch(path + "/availability", headers=auth_headers, json={"available": True}).status_code == 200
    assert agent_menu(client, agent_headers) == initial
    assert client.delete(path, headers=auth_headers).status_code == 204
    assert pos_products(client, auth_headers, tenant["branch_id"]) == []
    assert agent_menu(client, agent_headers) == disabled
    assert agent_menu(client, sibling["headers"]) == other


def test_archiving_is_scoped_idempotent_and_preserves_order_history(
    client, tenant, auth_headers, sibling, monkeypatch,
):
    product_id = tenant["product_id"]
    path = f"/api/v1/catalog/products/{product_id}"
    variant_path = f"/api/v1/catalog/variants/{sibling['variant_id']}"
    payload = {"branch_id": tenant["branch_id"], "channel": "takeaway",
               "items": [{"product_id": product_id, "quantity": 1, "variant_name": "Chica"}]}
    order = client.post("/api/v1/orders", headers={**auth_headers, "Idempotency-Key": "before-archive"}, json=payload)
    assert order.status_code == 201, order.text
    assert client.delete(path, headers={**auth_headers, "X-Dev-Role": "cashier"}).status_code == 403
    assert client.delete(path, headers={**auth_headers, "X-Branch-Id": str(sibling["branch_id"])}).status_code == 404

    events = []

    async def capture(branch, event, data):
        events.append((branch, event))

    monkeypatch.setattr(api.hub, "broadcast", capture)
    for _ in range(2):
        assert client.delete(path, headers={**auth_headers, "X-Dev-Role": "menu_manager"}).status_code == 204
    assert events == [(tenant["branch_id"], "catalog.product_archived")]
    for edit, values in [
        (path + "/availability", {"available": True}),
        (variant_path + "/availability", {"available": True}),
        (path, {"available": True, "name": "Nombre anterior"}),
        (variant_path, {"name": "Grande"}),
    ]:
        assert client.patch(edit, headers=auth_headers, json=values).status_code == 404
    historical = client.get(f"/api/v1/orders/{order.json()['id']}", headers=auth_headers)
    assert historical.status_code == 200
    assert historical.json()["items"] == order.json()["items"]
    new_order = client.post("/api/v1/orders", headers={**auth_headers, "Idempotency-Key": "after-archive"}, json=payload)
    assert new_order.status_code == 422


def test_menu_copy_excludes_an_archived_source_and_keeps_a_live_product(client, tenant, auth_headers):
    with SessionLocal.begin() as db:
        base = db.get(Product, tenant["product_id"])
        db.add(Product(business_id=base.business_id, branch_id=base.branch_id,
                       category_id=base.category_id, sku="PASTA", name="Pasta", price=12))
    assert client.delete(f"/api/v1/catalog/products/{tenant['product_id']}", headers=auth_headers).status_code == 204
    admin = {"X-Dev-Auth": "test-token", "X-Dev-Role": "superadmin"}
    branch = client.post("/api/v1/branches", params={"business_id": tenant["business_id"]}, headers=admin,
                         json={"name": "Destino", "slug": "destino", "copy_menu_from_branch_id": tenant["branch_id"]})
    assert branch.status_code == 201, branch.text
    assert [p["name"] for p in pos_products(client, admin, branch.json()["id"])] == ["Pasta"]


def test_menu_copy_cannot_restore_a_locally_archived_sku(client, tenant, auth_headers, sibling):
    source_id = tenant["branch_id"]
    target_id = sibling["branch_id"]
    admin = {"X-Dev-Auth": "test-token", "X-Dev-Role": "superadmin"}
    target_owner = {**auth_headers, "X-Branch-Id": str(target_id)}
    path = f"/api/v1/branches/{target_id}/menu-copy"

    def preview():
        result = client.get(path, params={"source_branch_id": source_id}, headers=admin)
        assert result.status_code == 200
        return result.json()

    old = preview()
    assert not old["conflicts"]
    assert client.delete(f"/api/v1/catalog/products/{sibling['product_id']}", headers=target_owner).status_code == 204
    current = preview()
    assert any("PIZZA" in message for message in current["conflicts"])
    for revision in [old["revision"], current["revision"]]:
        result = client.post(path, headers=admin, json={"source_branch_id": source_id, "preview_revision": revision})
        assert result.status_code == 409
    assert not pos_products(client, target_owner, target_id)
    assert [p["id"] for p in pos_products(client, auth_headers, source_id)] == [tenant["product_id"]]


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="Requires independent transactions and row locks")
@pytest.mark.parametrize("target", ["product", "variant"])
def test_availability_request_in_flight_cannot_revive_an_archived_product(
    client, tenant, auth_headers, agent_headers, sibling, monkeypatch, target,
):
    locked, competing_write, release = Event(), Event(), Event()
    set_available = api.set_product_availability
    lock_rows = api.lock_rows

    def hold_archive(db, product, available):
        if product.archived_at:
            locked.set()
            assert release.wait(10)
        return set_available(db, product, available)

    def observe_lock(db, statement, model):
        if locked.is_set() and model is Product:
            competing_write.set()
        return lock_rows(db, statement, model)

    monkeypatch.setattr(api, "set_product_availability", hold_archive)
    monkeypatch.setattr(api, "lock_rows", observe_lock)
    path = f"/api/v1/catalog/products/{tenant['product_id']}"
    stale_path = path if target == "product" else f"/api/v1/catalog/variants/{sibling['variant_id']}"
    # Separate ASGI workers, so a transaction waiting for its lock can actually overlap the other.
    with TestClient(client.app) as other_terminal, ThreadPoolExecutor(max_workers=2) as workers:
        archive = workers.submit(client.delete, path, headers=auth_headers)
        try:
            assert locked.wait(10)
            stale = workers.submit(other_terminal.patch, stale_path + "/availability", headers=auth_headers,
                                   json={"available": True})
            assert competing_write.wait(10)
        finally:
            release.set()
        assert archive.result(timeout=10).status_code == 204
        assert stale.result(timeout=10).status_code == 404
    product, = agent_menu(client, agent_headers)["products"]
    assert not product["available"] and not product["variants"][0]["available"]
    assert not pos_products(client, auth_headers, tenant["branch_id"])
