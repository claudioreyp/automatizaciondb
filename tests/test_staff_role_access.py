from datetime import datetime, timezone
from importlib import import_module
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, select, text

from app import auth, auth_sessions
from app.database import SessionLocal
from app.models import (
    Branch, CashRegister, CashSession, Membership, Order, Payment, RestaurantTable, StaffMember,
    StaffMemberBranch, StaffMemberCashRegister, StaffMemberRole,
)
from app.realtime import staff_notification
from test_command_workflow import create_order, send_order
from test_pos_printing import enable as enable_printing, jobs


@pytest.fixture
def staff_session(tenant, monkeypatch):
    # Resolve a fresh real POS membership for each request, including direct resource lookups.
    monkeypatch.setattr(auth, "decode_access_token", lambda token: {"sub": token})
    monkeypatch.setattr(auth_sessions, "validate_provider_session", lambda *args: None)

    def create(roles, *, branches=None, registers=None):
        subject = uuid4().hex
        business_id = tenant["business_id"]
        branches = [tenant["branch_id"]] if branches is None else branches
        with SessionLocal.begin() as db:
            member = StaffMember(first_name="Staff", last_name="Test", business_id=business_id,
                                 email_access=True, auth_user_id=subject)
            db.add_all([member, Membership(auth_user_id=subject, email=f"{subject}@example.test",
                        business_id=business_id, branch_id=branches[0], role="owner", active=True)])
            db.flush()
            db.add_all([StaffMemberRole(staff_member_id=member.id, business_id=business_id, role=role)
                        for role in roles])
            db.add_all([StaffMemberBranch(staff_member_id=member.id, business_id=business_id, branch_id=branch)
                        for branch in branches])
            db.add_all([StaffMemberCashRegister(staff_member_id=member.id, register_id=register)
                        for register in (registers or [])])
        return {"Authorization": f"Bearer {subject}", "X-Business-Id": str(business_id)}
    return create


def second_register(tenant):
    with SessionLocal.begin() as db:
        register = CashRegister(business_id=tenant["business_id"], branch_id=tenant["branch_id"], name="Segunda")
        db.add(register)
        db.flush()
        return register.id


def test_last_branch_is_account_specific_and_revalidated(client, tenant, staff_session):
    principal = tenant["branch_id"]
    with SessionLocal.begin() as db:
        branch = Branch(business_id=tenant["business_id"], name="La tiendita", slug="tiendita")
        db.add(branch)
        db.flush()
        store = branch.id
    owner = staff_session(["owner"], branches=[principal, store])
    other = staff_session(["owner"], branches=[principal, store])
    waiter = staff_session(["waiter"], branches=[store])
    context = "/api/v1/context"
    select = f"{context}/preferred-branch/"
    first = client.get(context, headers=owner).json()
    assert [branch["id"] for branch in first["branches"]] == [store, principal]
    assert first["preferred_branch_id"] == principal
    for branch in [store, principal, store]:
        assert client.put(f"{select}{branch}", headers=owner).status_code == 204
        assert client.get(context, headers=owner).json()["preferred_branch_id"] == branch
    assert client.get(context, headers=other).json()["preferred_branch_id"] == principal
    assert client.get(context, headers=waiter).json()["preferred_branch_id"] == store
    assert client.put(f"{select}{principal}", headers=waiter).status_code == 403
    assert client.put(f"{select}{tenant['other_branch_id']}", headers=owner).status_code == 403
    with SessionLocal.begin() as db:
        db.get(Branch, store).active = False
    assert client.get(context, headers=owner).json()["preferred_branch_id"] == principal
    assert client.get(context, headers=waiter).json()["preferred_branch_id"] is None


def test_creating_a_local_cashier_keeps_current_branch(client, tenant, auth_headers):
    with SessionLocal.begin() as db:
        sibling = Branch(business_id=tenant["business_id"], name="La tiendita", slug="tiendita")
        db.add(sibling)
        db.flush()
        second = sibling.id
        register = CashRegister(business_id=tenant["business_id"], branch_id=second, name="Caja")
        db.add(register)
        db.flush()
        second_register_id = register.id
    payload = {"first_name": "Nueva", "last_name": "Cajera", "pin": "3712", "roles": ["cashier"],
               "branch_ids": [tenant["branch_id"], second], "cash_register_ids": [tenant["register_id"], second_register_id]}
    headers = {**auth_headers, "X-Branch-Id": str(second), "Idempotency-Key": "local-cashier"}
    assert client.post("/api/v1/settings/members", json=payload, headers=headers).status_code == 422
    payload.update(branch_ids=[tenant["branch_id"]], cash_register_ids=[tenant["register_id"]])
    assert client.post("/api/v1/settings/members", json=payload, headers=headers).status_code == 422
    payload.update(branch_ids=[second], cash_register_ids=[second_register_id])
    created = client.post("/api/v1/settings/members", json=payload, headers=headers)
    assert created.status_code == 201, created.text
    assert created.json()["branch_ids"] == [second]


def test_cut_history_filters_and_options_cover_all_authorized_pages(client, tenant, staff_session, auth_headers):
    register = tenant["register_id"]
    second = second_register(tenant)
    hidden = second_register(tenant)
    unused = second_register(tenant)
    cashier = staff_session(["cashier"], registers=[register, second])
    with SessionLocal.begin() as db:
        other = CashRegister(branch_id=tenant["other_branch_id"], business_id=tenant["other_business_id"],
                             name="Otra sucursal")
        db.add(other)
        db.flush()
        db.add(Membership(auth_user_id="legacy", full_name="Autor anterior", role="cashier",
                          branch_id=tenant["branch_id"], business_id=tenant["business_id"]))

        def add_cut(register_id, actor, name, day, *, status="closed"):
            box = db.get(CashRegister, register_id)
            session = CashSession(register_id=register_id, branch_id=box.branch_id, business_id=box.business_id,
                                  status=status, opened_by="opening-actor", closed_by=actor, actor_display_name=name,
                                  closed_at=datetime(2026, 11, day, 18, tzinfo=timezone.utc), result="balanced")
            db.add(session)
            db.flush()
            return session.id

        add_cut(register, "legacy", None, 18)
        original = add_cut(register, "actor-1", "Nombre anterior", 19)
        chosen = add_cut(register, "actor-1", "Ana", 20)
        add_cut(second, "actor-2", "Ana", 21)
        archived_cut = add_cut(hidden, "excluded", "Sin acceso", 22)
        archived = db.get(CashRegister, hidden)
        archived.name = "Caja anterior"
        archived.active = False
        archived.archived_at = datetime(2026, 11, 23, tzinfo=timezone.utc)
        add_cut(other.id, "external", "Otro negocio", 23)
        add_cut(register, "not-closed", "Turno abierto", 24, status="open")

    url = "/api/v1/cash/cuts"
    params = {"branch_id": tenant["branch_id"], "page_size": 1, "include_creators": True}
    response = client.get(url, params={**params, "page": 2}, headers=cashier)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["total"] == data["pages"] == 4
    assert data["items"][0]["id"] == chosen
    creators = [{"id": "actor-1", "name": "Ana"}, {"id": "actor-2", "name": "Ana"},
                {"id": "legacy", "name": "Autor anterior"}]
    assert data["creators"] == creators
    assert {box["id"] for box in data["registers"]} == {register, second}
    filters = {**params, "cut_id": original, "created_by": "actor-1", "date_from": "2026-11-19",
               "date_to": "2026-11-19", "register_id": register, "result": "balanced"}
    filtered = client.get(url, params=filters, headers=cashier).json()
    assert filtered["creators"] == creators and filtered["total"] == 1
    assert filtered["registers"] == data["registers"]
    record, = filtered["items"]
    assert (record["id"], record["created_by"], record["created_by_id"]) == (original, "Nombre anterior", "actor-1")
    assert client.get(url, params={**filters, "created_by": "actor-2"}, headers=cashier).json()["total"] == 0
    assert client.get(url, params={**params, "register_id": hidden}, headers=cashier).status_code == 404
    archive = client.get(url, params={**params, "register_id": hidden}, headers=auth_headers)
    assert archive.status_code == 200, archive.text
    assert [cut["id"] for cut in archive.json()["items"]] == [archived_cut]
    assert {box["id"]: box["name"] for box in archive.json()["registers"]} == {
        register: "Caja", second: "Segunda", hidden: "Caja anterior",
    }
    branch = {"branch_id": tenant["branch_id"]}
    operating = client.get("/api/v1/cash/registers", params=branch, headers=auth_headers)
    assert {box["id"] for box in operating.json()} == {register, second, unused}
    assert not {"creators", "registers"}.intersection(client.get(url, params=branch, headers=cashier).json())


@pytest.mark.parametrize("available_count", [0, 1, 2])
@pytest.mark.parametrize("restricted", [True, False], ids=["cashier", "owner"])
def test_deferred_checkout_uses_only_active_authorized_registers(
    client, tenant, staff_session, auth_headers, available_count, restricted,
):
    registers = [tenant["register_id"], second_register(tenant)]
    if restricted:
        actor = staff_session(["cashier"], registers=registers[:available_count])
    else:
        actor = auth_headers
        with SessionLocal.begin() as db:
            for register_id in registers[available_count:]:
                db.get(CashRegister, register_id).active = False
    order = create_order(client, tenant, auth_headers, dine_in=True)
    endpoint = f"/api/v1/orders/{order['id']}/table-checkout/start"
    headers = {**actor, "Idempotency-Key": "deferred"}
    body = {"expected_version": order["version"], "defer_register": True}
    result = client.post(endpoint, headers=headers, json=body)
    if not available_count:
        assert result.status_code == 403
        with SessionLocal() as db:
            assert db.get(Order, order["id"]).checkout_started_at is None
        return
    assert result.status_code == 200, result.text
    prepared = result.json()["order"]
    assert prepared["checkout_started_at"]
    assert prepared["checkout_register_id"] == (registers[0] if available_count == 1 else None)
    assert client.post(endpoint, headers=headers, json=body).json() == result.json()


@pytest.mark.parametrize("already_paid", [False, True])
def test_cashier_selects_register_at_payment_or_releases_an_already_paid_table(
    client, tenant, staff_session, auth_headers, already_paid,
):
    enable_printing(tenant)
    assigned = tenant["register_id"]
    second = second_register(tenant)
    cashier = staff_session(["cashier"], registers=[assigned, second])
    order = create_order(client, tenant, auth_headers, dine_in=True)
    base = f"/api/v1/orders/{order['id']}"
    payment = {"method": "card", "amount": order["total"], "register_id": second}
    if already_paid:
        prior = client.post(base + "/payments", headers={**cashier, "Idempotency-Key": "prior"},
                            json={**payment, "expected_version": order["version"]})
        assert prior.status_code == 201, prior.text
        order = prior.json()["order"]
    start = base + "/table-checkout/start"
    assert client.post(start, headers={**cashier, "Idempotency-Key": "legacy"},
                       json={"expected_version": order["version"]}).status_code == 409
    prepared = client.post(start, headers={**cashier, "Idempotency-Key": "deferred"},
                           json={"expected_version": order["version"], "defer_register": True})
    assert prepared.status_code == 200, prepared.text
    assert prepared.json()["order"]["checkout_register_id"] is None
    receipt, = jobs(client, order, auth_headers)["items"]
    assert receipt["job_type"] == "customer_receipt"
    pay = base + "/table-checkout/pay"
    body = {"expected_version": prepared.json()["order"]["version"], "payments": [] if already_paid else [payment]}
    if already_paid:
        no_registers = staff_session(["cashier"], registers=[])
        assert client.post(pay, headers={**no_registers, "Idempotency-Key": "denied"}, json=body).status_code == 403
    else:
        forbidden = {**payment, "register_id": second_register(tenant)}
        assert client.post(pay, headers={**cashier, "Idempotency-Key": "denied"},
                           json={**body, "payments": [forbidden]}).status_code == 404
    headers = {**cashier, "Idempotency-Key": "release"}
    paid = client.post(pay, headers=headers, json=body)
    assert paid.status_code == 200, paid.text
    assert paid.json()["order"]["checkout_register_id"] is None
    assert paid.json()["order"]["table_released_at"]
    assert paid.json()["table"]["status"] == "available"
    assert client.post(pay, headers=headers, json=body).json() == paid.json()
    assert jobs(client, order, auth_headers)["items"] == [receipt]
    with SessionLocal() as db:
        only_payment = db.scalars(select(Payment)).one()
        assert db.get(CashSession, only_payment.cash_session_id).register_id == second


def test_waiter_sends_table_check_to_assigned_cashier_after_kitchen_completes(client, tenant, staff_session):
    assigned = tenant["register_id"]
    other = second_register(tenant)
    waiter = staff_session(["waiter"], registers=[assigned])
    cook = staff_session(["kitchen"])
    cashier = staff_session(["cashier"], registers=[assigned])
    other_cashier = staff_session(["cashier"], registers=[other])
    order = create_order(client, tenant, waiter, dine_in=True)
    sent = send_order(client, order, waiter)
    ticket = sent["tickets"][0]
    command_url = f"/api/v1/kitchen/commands/{ticket['id']}/complete"
    completed = client.post(command_url, headers={**cook, "Idempotency-Key": "cook"},
                            json={"expected_status": "queued", "expected_version": ticket["version"]})
    assert completed.status_code == 200, completed.text
    assert "total" not in completed.json()["order"]
    assert client.get(f"/api/v1/orders/{order['id']}", headers=cook).status_code == 403
    start = f"/api/v1/orders/{order['id']}/table-checkout/start"
    version = completed.json()["order"]["version"]
    assert client.post(start, headers={**cashier, "Idempotency-Key": "mixed"},
                       json={"register_id": assigned, "defer_register": True}).status_code == 422
    assert client.post(start, headers={**waiter, "Idempotency-Key": "defer"},
                       json={"expected_version": version, "defer_register": True}).status_code == 403
    bad = client.post(start, headers={**waiter, "Idempotency-Key": "wrong"},
                      json={"expected_version": version, "register_id": other})
    assert bad.status_code == 404
    handoff = client.post(start, headers={**waiter, "Idempotency-Key": "handoff"},
                          json={"expected_version": version, "register_id": assigned})
    assert handoff.status_code == 200, handoff.text
    assert handoff.json()["order"]["checkout_register_id"] == assigned
    continued = client.post(start, headers={**cashier, "Idempotency-Key": "preserve-handoff"},
                            json={"expected_version": handoff.json()["order"]["version"], "defer_register": True})
    assert continued.status_code == 200, continued.text
    assert continued.json()["order"]["checkout_register_id"] == assigned
    with SessionLocal() as db:
        assert db.query(Payment).count() == db.query(CashSession).count() == 0
    pay = f"/api/v1/orders/{order['id']}/table-checkout/pay"
    payload = {"expected_version": handoff.json()["order"]["version"], "payments": [{"method": "card", "amount": 20}]}
    assert client.post(pay, headers={**waiter, "Idempotency-Key": "waiter-pay"}, json=payload).status_code == 403
    assert client.post(pay, headers={**other_cashier, "Idempotency-Key": "other-pay"}, json=payload).status_code == 404
    wrong_payment = {**payload, "payments": [{"method": "card", "amount": 20, "register_id": other}]}
    assert client.post(pay, headers={**cashier, "Idempotency-Key": "wrong-pay"}, json=wrong_payment).status_code == 409
    paid = client.post(pay, headers={**cashier, "Idempotency-Key": "pay"}, json=payload)
    assert paid.status_code == 200, paid.text
    assert paid.json()["order"]["id"] == order["id"]
    assert paid.json()["order"]["payment_status"] == "paid"
    assert paid.json()["table"]["status"] == "available"
    with SessionLocal() as db:
        payment = db.scalars(select(Payment)).one()
        assert db.get(CashSession, payment.cash_session_id).register_id == assigned
        assert db.get(RestaurantTable, tenant["table_id"]).status == "available"


def test_integration_order_is_visible_to_cashier_and_kitchen_in_its_branch(client, tenant, staff_session, auth_headers):
    cashier = staff_session(["cashier"], registers=[tenant["register_id"]])
    cook = staff_session(["kitchen"])
    waiter = staff_session(["waiter"], registers=[tenant["register_id"]])
    integrated = client.post("/api/v1/integrations/orders/draft", headers={
        "X-Integration-Token": "test-integration-token", "Idempotency-Key": "verified-incoming-order",
    }, json={"branch_id": tenant["branch_id"], "source": "n8n", "channel": "whatsapp",
             "external_reference": "verified-order", "customer_name": "Cliente", "customer_phone": "+51987654321",
             "items": [{"product_id": tenant["product_id"], "quantity": 1}]})
    assert integrated.status_code == 201, integrated.text
    order = integrated.json()
    assert "checkout_register_id" not in order
    assert client.get(f"/api/v1/orders/{order['id']}", headers=cashier).status_code == 200
    assert client.get(f"/api/v1/orders/{order['id']}", headers=waiter).status_code == 404
    assert client.get(f"/api/v1/orders/{order['id']}", headers=cook).status_code == 403
    sent = send_order(client, order, cashier, key="send-integrated")
    kitchen_url = f"/api/v1/kitchen/commands?branch_id={tenant['branch_id']}"
    kitchen = client.get(kitchen_url, headers=cook)
    assert kitchen.status_code == 200 and kitchen.json()["items"][0]["id"] == sent["tickets"][0]["id"]
    assert client.get(kitchen_url, headers=waiter).json()["total"] == 0
    foreign = tenant["other_branch_id"]
    assert client.get(f"/api/v1/kitchen/commands?branch_id={foreign}", headers=cook).status_code in (403, 404)
    assert client.get(f"/api/v1/tables?branch_id={foreign}", headers=waiter).status_code in (403, 404)


def test_multi_role_and_branch_reassignment_enforced_without_branch_header(client, tenant, staff_session):
    with SessionLocal.begin() as db:
        sibling = Branch(business_id=tenant["business_id"], name="Otra sede", slug="otra")
        db.add(sibling)
        db.flush()
        sibling_id = sibling.id
    multi = staff_session(["kitchen", "sales_analyst"], branches=[tenant["branch_id"], sibling_id])
    cashier = staff_session(["cashier"], registers=[tenant["register_id"]])
    for branch_id in (tenant["branch_id"], sibling_id):
        response = client.get("/api/v1/me", headers={**multi, "X-Branch-Id": str(branch_id)})
        assert response.status_code == 200, response.text
        assert set(response.json()["roles"]) == {"kitchen", "sales_analyst"}
        assert set(response.json()["branch_ids"]) == {tenant["branch_id"], sibling_id}
        assert client.get(f"/api/v1/kitchen/commands?branch_id={branch_id}", headers=multi).status_code == 200
        assert client.get(f"/api/v1/reports/dashboard?branch_id={branch_id}&date_from=2026-11-01&date_to=2026-11-27", headers=multi).status_code == 200
        assert client.get(f"/api/v1/cash/sessions?branch_id={branch_id}", headers=multi).status_code == 403
    assert client.get(f"/api/v1/reports/dashboard?branch_id={tenant['branch_id']}&date_from=2026-11-01&date_to=2026-11-27", headers=cashier).status_code == 403
    assert client.get(f"/api/v1/orders?branch_id={sibling_id}", headers=cashier).status_code in (403, 404)


def test_registers_are_required_scoped_and_unchanged_on_rejected_assignment(client, tenant, auth_headers):
    other = second_register(tenant)
    branches = [tenant["branch_id"]]
    payload = {"first_name": "Cajera", "last_name": "Prueba", "pin": "0007", "roles": ["cashier"], "branch_ids": branches}
    url = "/api/v1/settings/members"
    headers = {**auth_headers, "Idempotency-Key": "register-selection"}
    assert client.post(url, headers=headers, json=payload).status_code == 422
    created = client.post(url, headers=headers, json={**payload, "cash_register_ids": [other]})
    assert created.status_code == 201, created.text
    assert created.json()["cash_register_ids"] == [other]
    edited = client.patch(f"{url}/{created.json()['id']}", headers={**auth_headers, "Idempotency-Key": "invalid"},
                          json={"roles": ["kitchen"], "cash_register_ids": [other], "expected_version": 1})
    assert edited.status_code == 422
    current = client.get(f"{url}/{created.json()['id']}", headers=auth_headers).json()
    assert current["roles"] == ["cashier"] and current["cash_register_ids"] == [other]


def test_limited_realtime_events_only_invalidate_authorized_views():
    user = auth.AuthContext("employee", "kitchen", 1, 1, roles=("kitchen",), cash_register_ids=())
    assert staff_notification(user, "cash.movement_created", {"register_id": 1}) is None
    assert staff_notification(user, "order.updated", {"total": 100}) is None
    assert staff_notification(user, "kitchen.ticket_updated", {"order": {"total": 100}}) == {
        "event": "kitchen.ticket_updated", "payload": {},
    }

def test_members_pagination_and_branches_of_accessible_registers(client, tenant, staff_session):
    with SessionLocal.begin() as db:
        sibling = Branch(business_id=tenant["business_id"], name="Segunda sede", slug="otra")
        db.add(sibling)
        db.flush()
        sibling_id = sibling.id
        db.add(CashRegister(business_id=tenant["business_id"], branch_id=sibling.id, name="Caja ajena"))
    personnel = staff_session(["members_manager"])
    staff_session(["kitchen"])
    staff_session(["cashier"], branches=[sibling_id])
    response = client.get("/api/v1/settings/members?page=2&page_size=1", headers=personnel)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["total"] == 2 and len(data["items"]) == 1
    assert [row["id"] for row in data["cash_registers"]] == [tenant["register_id"]]
    assert client.get(f"/api/v1/cash/registers?branch_id={tenant['branch_id']}", headers=personnel).status_code == 403


def test_cash_scope_precedes_replaying_a_payment_and_applies_to_explicit_sessions(client, tenant, staff_session, auth_headers):
    assigned = tenant["register_id"]
    other = second_register(tenant)
    cashier = staff_session(["cashier"], registers=[assigned])
    order = create_order(client, tenant, auth_headers)
    opened = client.post("/api/v1/cash/sessions/open", headers=auth_headers,
                         json={"register_id": other, "opening_amount": 0})
    assert opened.status_code == 201
    url = f"/api/v1/orders/{order['id']}/payments"
    payload = {"method": "cash", "amount": 5, "cash_session_id": opened.json()["id"]}
    headers = {**auth_headers, "Idempotency-Key": "register-key"}
    recorded = client.post(url, headers=headers, json=payload)
    assert recorded.status_code == 201
    for key in ("register-key", "different-key"):
        assert client.post(url, headers={**cashier, "Idempotency-Key": key}, json=payload).status_code == 404
    assert client.get(f"/api/v1/cash/sessions?branch_id={tenant['branch_id']}", headers=cashier).json() == []
    assert client.get(f"/api/v1/cash/registers/{other}/movements", headers=cashier).status_code == 404
    with SessionLocal() as db:
        assert db.query(Payment).count() == 1


def test_register_migration_preserves_existing_access_and_explicit_assignments():
    migration = import_module("migrations.versions.20261127_0032_staff_registers")
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        for ddl in (
            "CREATE TABLE staff_members (id INTEGER PRIMARY KEY)",
            "CREATE TABLE staff_member_roles (staff_member_id INTEGER, business_id INTEGER, role TEXT)",
            "CREATE TABLE staff_member_branches (staff_member_id INTEGER, business_id INTEGER, branch_id INTEGER)",
            "CREATE TABLE cash_registers (id INTEGER PRIMARY KEY, branch_id INTEGER, business_id INTEGER, active BOOLEAN, archived_at TEXT)",
            "CREATE TABLE orders (id INTEGER PRIMARY KEY)",
            "INSERT INTO staff_members VALUES (1),(2)",
            "INSERT INTO staff_member_roles VALUES (1,2,'waiter'),(1,2,'cashier'),(2,2,'kitchen')",
            "INSERT INTO staff_member_branches VALUES (1,2,3),(2,2,3)",
            "INSERT INTO cash_registers VALUES (4,3,2,1,NULL),(5,3,2,1,NULL),(6,3,2,0,NULL),(7,9,2,1,NULL),(8,3,9,1,NULL)",
        ):
            conn.execute(text(ddl))
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
            rows = "SELECT staff_member_id, register_id FROM staff_member_cash_registers ORDER BY register_id"
            assert conn.execute(text(rows)).all() == [(1, 4), (1, 5)]
            conn.execute(text("DELETE FROM staff_member_cash_registers WHERE register_id=5"))
            migration.upgrade()
            assert conn.execute(text(rows)).all() == [(1, 4)]
            assert inspect(conn).get_foreign_keys("orders")[0]["referred_table"] == "cash_registers"
            migration.downgrade()
            assert not inspect(conn).has_table("staff_member_cash_registers")
    engine.dispose()


def test_branch_menu_and_personnel_roles_have_distinct_management_rights(client, tenant, staff_session):
    branch = tenant["branch_id"]
    branch_manager = staff_session(["branch_manager"])
    menu = staff_session(["menu_manager"])
    personnel = staff_session(["members_manager"])
    admin = staff_session(["administrator"])
    empty = staff_session([])
    profile = f"/api/v1/settings/branches/{branch}/profile"
    assert client.get(profile, headers=branch_manager).status_code == 200
    assert client.patch(f"/api/v1/branches/{branch}", headers=branch_manager, json={"active": False}).status_code == 403
    assert client.post("/api/v1/catalog/categories", headers=menu, json={"branch_id": branch, "name": "Tés"}).status_code == 201
    assert client.post("/api/v1/catalog/categories", headers=branch_manager, json={"branch_id": branch, "name": "No"}).status_code == 403
    assert client.get(f"/api/v1/settings/audit?branch_id={branch}", headers=personnel).status_code == 200
    assert client.get("/api/v1/settings/members", headers=menu).status_code == 403
    assert client.get("/api/v1/settings/members", headers=admin).status_code == 200
    assert client.get("/api/v1/me", headers=empty).json()["roles"] == []
    assert client.get(f"/api/v1/orders?branch_id={branch}", headers=empty).status_code == 403
    assert client.get(f"/api/v1/catalog?branch_id={branch}", headers=empty).status_code == 403
    with SessionLocal() as db:
        member_id = db.scalar(select(StaffMember.id).where(StaffMember.auth_user_id == menu["Authorization"].split()[1]))
    denied = client.patch(f"/api/v1/settings/members/{member_id}", headers={**personnel, "Idempotency-Key": "manager"},
                          json={"first_name": "Cambio", "expected_version": 1})
    assert denied.status_code == 403
