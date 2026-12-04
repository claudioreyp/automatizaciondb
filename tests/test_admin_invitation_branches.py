import pytest
from sqlalchemy import select

from app.database import SessionLocal
from app.models import Branch, Invitation, utcnow


HEADERS = {"X-Dev-Auth": "test-token", "X-Dev-Role": "superadmin", "X-Dev-User": "test-admin"}


@pytest.mark.parametrize("role", ["cashier", "waiter", "dispatcher"])
def test_new_operational_invitation_requires_an_active_branch(client, tenant, role):
    path = "/api/v1/admin/invitations"
    body = {"business_id": tenant["business_id"], "email": "staff@example.test", "role": role}
    with SessionLocal.begin() as db:
        closed = Branch(business_id=tenant["business_id"], slug="closed", name="Closed", active=False)
        archived = Branch(business_id=tenant["business_id"], slug="archived", name="Archived", archived_at=utcnow())
        db.add_all([closed, archived])
        db.flush()
        invalid = [None, 0, tenant["other_branch_id"], closed.id, archived.id]
    allowed = client.post(path, json=dict(body, branch_id=tenant["branch_id"]), headers=HEADERS)
    assert allowed.status_code == 201, allowed.text
    for unavailable in invalid:
        refused = client.post(path, json=dict(body, branch_id=unavailable), headers=HEADERS)
        assert refused.status_code == 422
    with SessionLocal() as db:
        stored = db.scalars(select(Invitation).where(Invitation.email == body["email"])).one()
        assert (stored.branch_id, stored.status) == (tenant["branch_id"], "pending")


@pytest.mark.parametrize("role", ["owner", "manager", "kitchen"])
def test_other_admin_invitations_keep_the_business_scope(client, tenant, role):
    result = client.post("/api/v1/admin/invitations", headers=HEADERS, json={
        "business_id": tenant["business_id"], "email": "member@example.test", "role": role,
    })
    assert result.status_code == 201, result.text
    assert result.json()["branch_id"] is None
