"""Branch-scoped delegation for manual boletas and facturas."""
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from ..auth import AuthContext, order_access_filters
from ..models import Order, StaffMember, StaffMemberBranch, StaffMemberRole
from ..services import audit
from ..settings_service import actor_display_name
from .models import FiscalSalesGrant


def fiscal_manager(user: AuthContext) -> bool:
    return bool({user.role, *user.roles} & {"owner", "manager"})


def delegated_sales(db: Session, user: AuthContext) -> bool:
    if not (user.device_id and user.staff_member_id and user.branch_id and user.business_id
            and {user.role, *user.roles}.intersection({"cashier", "waiter"})):
        return False
    return db.scalar(select(exists().where(
        FiscalSalesGrant.staff_member_id == user.staff_member_id, FiscalSalesGrant.branch_id == user.branch_id,
        StaffMember.id == FiscalSalesGrant.staff_member_id, StaffMember.active.is_(True),
        StaffMember.archived_at.is_(None), StaffMember.business_id == user.business_id)))


def require_sale_access(db, user, order_id, document_type=None):
    if fiscal_manager(user):
        return
    if document_type is not None and document_type not in {"01", "03"}:
        raise HTTPException(403, "El permiso de venta permite emitir boletas y facturas.")
    if not db.scalar(select(Order.id).where(Order.id == order_id, Order.business_id == user.business_id,
                     Order.branch_id == user.branch_id, *order_access_filters(user))):
        raise HTTPException(404, "Pedido no disponible para este miembro.")


class SalesGrantInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    expected_version: int = Field(ge=1)


def eligible_members(user):
    sales_role = exists().where(StaffMemberRole.staff_member_id == StaffMember.id,
        StaffMemberRole.business_id == user.business_id, StaffMemberRole.role.in_(("cashier", "waiter")))
    management_role = exists().where(StaffMemberRole.staff_member_id == StaffMember.id,
        StaffMemberRole.business_id == user.business_id, StaffMemberRole.role.in_(("owner", "manager")))
    return select(StaffMember).join(StaffMemberBranch, StaffMemberBranch.staff_member_id == StaffMember.id).where(
        StaffMember.business_id == user.business_id, StaffMember.active.is_(True), StaffMember.archived_at.is_(None),
        StaffMemberBranch.branch_id == user.branch_id, StaffMemberBranch.business_id == user.business_id,
        sales_role, ~management_role)


def grant_summary(member, enabled):
    return {"id": member.id, "name": f"{member.first_name} {member.last_name}".strip(),
            "enabled": enabled, "version": member.version}


def list_grants(db, user):
    granted = exists().where(FiscalSalesGrant.staff_member_id == StaffMember.id,
                             FiscalSalesGrant.branch_id == user.branch_id)
    rows = db.execute(eligible_members(user).add_columns(granted).order_by(
        StaffMember.first_name, StaffMember.last_name, StaffMember.id))
    return {"items": [grant_summary(member, enabled) for member, enabled in rows]}


def set_grant(db, user, member_id, body):
    member = db.scalar(eligible_members(user).where(StaffMember.id == member_id).with_for_update(of=StaffMember))
    if not member:
        raise HTTPException(404, "Cajero o mesero no disponible en esta sucursal.")
    grant = db.get(FiscalSalesGrant, (member.id, user.branch_id))
    if bool(grant) == body.enabled:
        return grant_summary(member, body.enabled)
    if member.version != body.expected_version:
        raise HTTPException(409, "El acceso del miembro cambió. Actualiza la lista antes de guardar.")
    if body.enabled:
        db.add(FiscalSalesGrant(staff_member_id=member.id, branch_id=user.branch_id))
    else:
        db.delete(grant)
    member.version += 1
    audit(db, user, "fiscal.sales_grant.changed", "staff_member", member.id, user.business_id,
          {"enabled": body.enabled}, branch_id=user.branch_id, actor_display_name=actor_display_name(db, user))
    db.commit()
    return grant_summary(member, body.enabled)
