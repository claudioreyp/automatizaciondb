"""Manual fiscal sales never grant settings, notes or access to another branch."""
from dataclasses import replace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.auth import AuthContext, get_current_user
from app.database import SessionLocal, engine
from app.fiscal.api import router
from app.fiscal.models import FiscalSalesGrant
from app.settings_service import replace_staff_access
from app.models import AuditEvent, Order, StaffMember, StaffMemberBranch, StaffMemberRole


def test_fiscal_grant_lifecycle_permissions_and_visible_orders(tenant, monkeypatch):
    monkeypatch.setenv("FISCAL_LOCAL_ENABLED", "true")
    business, branch = tenant["business_id"], tenant["branch_id"]
    with SessionLocal.begin() as db:
        waiter = StaffMember(business_id=business, first_name="Jorge", last_name="Pérez")
        db.add(waiter)
        db.flush()
        db.add_all([StaffMemberBranch(staff_member_id=waiter.id, business_id=business, branch_id=branch),
                    StaffMemberRole(staff_member_id=waiter.id, business_id=business, role="waiter")])
        table = Order(business_id=business, branch_id=branch, channel="dine_in", number="GRANT-1")
        delivery = Order(business_id=business, branch_id=branch, channel="delivery", number="GRANT-2")
        db.add_all([table, delivery])
        db.flush()
        member_id, table_id, delivery_id = waiter.id, table.id, delivery.id

    owner = AuthContext("owner", "owner", business, branch, staff_member_id=999, device_id=901)
    member = replace(owner, user_id="staff-test", staff_member_id=member_id, role="waiter")
    current = member
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: current
    root = "/api/v1/fiscal"
    path = f"{root}/sales-grants/{member_id}"
    with TestClient(app, client=("127.0.0.1", 60001)) as client:
        assert client.get(root + "/sales-profile").status_code == 403
        assert client.put(path, json={"enabled": True, "expected_version": 1}).status_code == 403
        current = owner
        assert client.get(root + "/sales-grants").json()["items"] == [
            {"id": member_id, "name": "Jorge Pérez", "enabled": False, "version": 1}]
        authorized = {"enabled": True, "expected_version": 1}
        assert client.put(path, json=authorized).json()["enabled"]
        assert client.put(path, json=authorized).json()["version"] == 2
        assert client.put(path, json={"enabled": False, "expected_version": 1}).status_code == 409
        current = replace(owner, business_id=tenant["other_business_id"], branch_id=tenant["other_branch_id"])
        assert client.get(root + "/sales-grants").json()["items"] == []
        assert client.put(path, json=authorized).status_code == 404

        current = member
        assert client.get(root + "/sales-profile").status_code == 200
        assert client.get(root + "/settings").status_code == 403
        assert client.get(root + "/sales-profile", headers={"X-Integration-Token": "synthetic"}).status_code == 403
        assert client.get(root + "/documents", params={"order_id": table_id}).status_code == 200
        assert client.get(root + "/documents", params={"order_id": delivery_id}).status_code == 404
        note = {"order_id": table_id, "expected_version": 1, "document_type": "07", "original_document_id": "x",
                "reason": "Ajuste sintético", "adjustment_amount": "10"}
        assert client.post(root + "/previews", json=note).status_code == 403
        current = replace(member, device_id=None)
        assert client.get(root + "/sales-profile").status_code == 403
        current = replace(owner, role="manager")
        assert client.put(path, json={"enabled": False, "expected_version": 2}).json()["enabled"] is False
        current = member
        assert client.get(root + "/sales-profile").status_code == 403
    with SessionLocal() as db:
        assert db.scalar(select(func.count(AuditEvent.id)).where(AuditEvent.action == "fiscal.sales_grant.changed")) == 2

@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="PostgreSQL enforces membership FK cascades")
def test_old_member_editor_preserves_continuous_grant_and_cannot_restore_a_removed_role(tenant):
    with SessionLocal.begin() as db:
        staff = StaffMember(business_id=tenant["business_id"], first_name="Cajera", last_name="de prueba")
        db.add(staff)
        db.flush()
        branch = tenant["branch_id"]
        for index, (roles, expected) in enumerate([(["cashier"], True), (["cashier", "waiter"], True),
                                                 (["kitchen"], False), (["cashier"], False)]):
            replace_staff_access(db, staff, roles=roles, branch_ids=[branch])
            db.flush()
            if not index:
                db.add(FiscalSalesGrant(staff_member_id=staff.id, branch_id=branch))
                db.flush()
            assert bool(db.scalar(select(FiscalSalesGrant.staff_member_id).where(
                FiscalSalesGrant.staff_member_id == staff.id, FiscalSalesGrant.branch_id == branch))) is expected
