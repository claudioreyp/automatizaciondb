from importlib import import_module
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, select, text

from app import auth, auth_sessions
from app.database import SessionLocal
from app.models import (
    Branch, CashRegister, CashSession, Membership, Payment, RestaurantTable, StaffMember,
    StaffMemberBranch, StaffMemberCashRegister, StaffMemberRole,
)
from app.realtime import staff_notification
from test_command_workflow import create_order, send_order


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
    bad = client.post(start, headers={**waiter, "Idempotency-Key": "wrong"},
                      json={"expected_version": version, "register_id": other})
    assert bad.status_code == 404
    handoff = client.post(start, headers={**waiter, "Idempotency-Key": "handoff"},
                          json={"expected_version": version, "register_id": assigned})
    assert handoff.status_code == 200, handoff.text
    assert handoff.json()["order"]["checkout_register_id"] == assigned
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
