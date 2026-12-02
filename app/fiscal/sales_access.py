"""Branch-scoped delegation for manual boletas and facturas."""
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from ..auth import AuthContext, order_access_filters
from ..models import CashRegister, CashSession, Order, Payment, StaffMember, StaffMemberBranch, StaffMemberRole
from ..services import audit
from ..settings_service import actor_display_name
from .config import FiscalSettings
from .models import FiscalSalesGrant


def can_manage_fiscal(user: AuthContext) -> bool:
    return bool(user.staff_member_id and user.device_id and {user.role, *user.roles} & {"owner", "manager"})


def sales_branches(db: Session, user: AuthContext, branches, *, hosted: bool) -> list[int]:
    paired = bool(user.device_id and user.staff_member_id)
    if not branches or not (paired or hosted and user.verified_account_session):
        return []
    if can_manage_fiscal(user) or hosted and user.has_role("owner", "manager", "superadmin"):
        return list(branches)
    if hosted and user.has_role("cashier"):
        if user.cash_register_ids is None:
            return list(branches)
        return list(db.scalars(select(CashRegister.branch_id).distinct().where(
            CashRegister.id.in_(user.cash_register_ids), CashRegister.business_id == user.business_id,
            CashRegister.branch_id.in_(branches), CashRegister.active.is_(True), CashRegister.archived_at.is_(None))))
    if not user.staff_member_id or not user.has_role("cashier", "waiter"):
        return []
    return list(db.scalars(select(FiscalSalesGrant.branch_id).join(StaffMember,
        StaffMember.id == FiscalSalesGrant.staff_member_id).where(
        FiscalSalesGrant.staff_member_id == user.staff_member_id, FiscalSalesGrant.branch_id.in_(branches),
        StaffMember.active.is_(True), StaffMember.archived_at.is_(None), StaffMember.business_id == user.business_id)))


def can_sell(db: Session, user: AuthContext, *, pilot: bool) -> bool:
    return bool(user.branch_id and sales_branches(db, user, [user.branch_id], hosted=pilot))


def require_sale_access(db, user, order_id, document_type=None):
    if can_manage_fiscal(user):
        return
    if document_type is not None and document_type not in {"01", "03"}:
        raise HTTPException(403, "El permiso de venta permite emitir boletas y facturas.")
    query = select(Order.id).where(Order.id == order_id, Order.business_id == user.business_id,
                                   Order.branch_id == user.branch_id, *order_access_filters(user))
    if user.has_role("cashier") and user.cash_register_ids is not None:
        # A completed delivery can carry the register on its payment alone.
        outside_registers = exists().where(Payment.order_id == Order.id, Payment.business_id == Order.business_id,
            Payment.status == "confirmed", CashSession.id == Payment.cash_session_id,
            CashSession.business_id == Order.business_id, CashSession.branch_id == Order.branch_id,
            CashSession.register_id.not_in(user.cash_register_ids))
        query = query.where((Order.checkout_register_id.is_(None) | Order.checkout_register_id.in_(user.cash_register_ids)),
                            ~outside_registers)
    if not db.scalar(query):
        raise HTTPException(404, "Pedido no disponible para este miembro.")


class SalesGrantInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    expected_version: int = Field(ge=1)


def eligible_members(user):
    pilot = FiscalSettings.from_env().allows_scope(user.business_id, user.branch_id)
    sales_role = exists().where(StaffMemberRole.staff_member_id == StaffMember.id,
        StaffMemberRole.business_id == user.business_id, StaffMemberRole.role.in_(("waiter",) if pilot else ("cashier", "waiter")))
    automatic_roles = ("owner", "administrator", "manager", "cashier") if pilot else ("owner", "manager")
    automatic_role = exists().where(StaffMemberRole.staff_member_id == StaffMember.id,
        StaffMemberRole.business_id == user.business_id, StaffMemberRole.role.in_(automatic_roles))
    return select(StaffMember).join(StaffMemberBranch, StaffMemberBranch.staff_member_id == StaffMember.id).where(
        StaffMember.business_id == user.business_id, StaffMember.active.is_(True), StaffMember.archived_at.is_(None),
        StaffMemberBranch.branch_id == user.branch_id, StaffMemberBranch.business_id == user.business_id,
        sales_role, ~automatic_role)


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
