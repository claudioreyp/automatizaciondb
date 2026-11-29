from __future__ import annotations

import hashlib
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

from fastapi import HTTPException
from sqlalchemy import Select, and_, case, func, or_, select
from sqlalchemy.orm import Session

from .auth import AuthContext
from .errors import CodedHTTPException
from .models import (
    Branch,
    AuditEvent,
    CashMovement,
    CashRegister,
    CashSession,
    Membership,
    Order,
    Payment,
    utcnow,
)
from .schemas import CashCutCreate


TWOPLACES = Decimal("0.01")
TRANSFER_METHODS = frozenset({"yape", "plin", "transfer", "online"})
ALLOWED_DENOMINATIONS = (
    Decimal("0.05"),
    Decimal("0.10"),
    Decimal("0.20"),
    Decimal("0.50"),
    Decimal("1"),
    Decimal("2"),
    Decimal("5"),
    Decimal("10"),
    Decimal("20"),
    Decimal("50"),
    Decimal("100"),
    Decimal("200"),
)
DENOMINATION_LABELS = {
    denomination: format(denomination, ".2f")
    for denomination in ALLOWED_DENOMINATIONS
}
MANUAL_MOVEMENT_TYPES = frozenset({"income", "withdrawal", "expense", "refund"})
REFUND_METHODS = ("cash", "card", "yape", "plin", "transfer", "online")


def cash_money(value: Decimal | int | float | str | None) -> Decimal:
    return Decimal(str(value or 0)).quantize(TWOPLACES, rounding=ROUND_HALF_UP)


def actor_display_name(
    db: Session,
    user: AuthContext,
    *,
    business_id: int,
    branch_id: int,
) -> str:
    memberships = list(
        db.scalars(
            select(Membership).where(
                Membership.auth_user_id == user.user_id,
                Membership.active.is_(True),
            )
        )
    )
    membership = next(
        (
            item
            for item in memberships
            if item.business_id == business_id and item.branch_id == branch_id
        ),
        None,
    )
    membership = membership or next(
        (
            item
            for item in memberships
            if item.business_id == business_id and item.branch_id is None
        ),
        None,
    )
    membership = membership or next(
        (item for item in memberships if item.role == "superadmin"),
        None,
    )
    if membership and membership.full_name.strip():
        return membership.full_name.strip()
    if user.email:
        return user.email.strip().lower()
    stable_suffix = hashlib.sha256(user.user_id.encode("utf-8")).hexdigest()[:8]
    return f"Usuario {stable_suffix}"


def actor_name_by_id(
    db: Session,
    actor_id: str | None,
    *,
    business_id: int,
    branch_id: int,
) -> str | None:
    if not actor_id:
        return None
    memberships = list(
        db.scalars(
            select(Membership).where(
                Membership.auth_user_id == actor_id,
                Membership.active.is_(True),
            )
        )
    )
    membership = next(
        (
            item
            for item in memberships
            if item.business_id == business_id and item.branch_id == branch_id
        ),
        None,
    )
    membership = membership or next(
        (
            item
            for item in memberships
            if item.business_id == business_id and item.branch_id is None
        ),
        None,
    )
    membership = membership or next(
        (item for item in memberships if item.role == "superadmin"),
        None,
    )
    if membership and membership.full_name.strip():
        return membership.full_name.strip()
    if membership and membership.email:
        return membership.email.strip().lower()
    stable_suffix = hashlib.sha256(actor_id.encode("utf-8")).hexdigest()[:8]
    return f"Usuario {stable_suffix}"


def _lock_branch(db: Session, business_id: int, branch_id: int) -> Branch:
    branch = db.scalar(
        select(Branch)
        .where(Branch.id == branch_id, Branch.business_id == business_id)
        # Serialize automatic selection without blocking the KEY SHARE lock
        # needed by a cut inserting a period with a branch foreign key.
        .with_for_update(key_share=True)
    )
    if not branch:
        raise HTTPException(status_code=404, detail="Branch not found")
    return branch


def lock_cash_register(
    db: Session,
    *,
    business_id: int,
    branch_id: int,
    register_id: int | None = None,
) -> CashRegister:
    if register_id is not None:
        register = db.scalar(
            select(CashRegister)
            .where(
                CashRegister.id == register_id,
                CashRegister.business_id == business_id,
                CashRegister.branch_id == branch_id,
                CashRegister.active.is_(True),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not register:
            raise CodedHTTPException(
                404,
                "Cash register not found for this branch",
                "CASH_REGISTER_NOT_FOUND",
            )
        return register

    _lock_branch(db, business_id, branch_id)
    register = db.scalar(
        select(CashRegister)
        .where(
            CashRegister.business_id == business_id,
            CashRegister.branch_id == branch_id,
            CashRegister.active.is_(True),
            CashRegister.is_default.is_(True),
        )
        .with_for_update()
    )
    if register:
        return register

    branch_registers = list(
        db.scalars(
            select(CashRegister)
            .where(
                CashRegister.business_id == business_id,
                CashRegister.branch_id == branch_id,
            )
            .order_by(CashRegister.id)
            .with_for_update()
        )
    )
    for item in branch_registers:
        item.is_default = False
    if branch_registers:
        db.flush()

    candidates = [item for item in branch_registers if item.active]
    if candidates:
        register = next(
            (
                item
                for item in candidates
                if item.name.strip().lower() in {"principal", "caja principal"}
            ),
            candidates[0],
        )
        register.is_default = True
        db.flush()
        return register

    register = CashRegister(
        business_id=business_id,
        branch_id=branch_id,
        name="Caja Principal",
        active=True,
        is_default=True,
    )
    db.add(register)
    db.flush()
    return register


def scoped_cash_register(
    db: Session,
    user: AuthContext,
    register_id: int,
    *,
    for_update: bool = False,
) -> CashRegister:
    statement = select(CashRegister).where(CashRegister.id == register_id)
    if not user.is_superadmin:
        if user.business_id is None:
            raise CodedHTTPException(404, "Cash register not found", "CASH_REGISTER_NOT_FOUND")
        statement = statement.where(CashRegister.business_id == user.business_id)
        if user.branch_id is not None:
            statement = statement.where(CashRegister.branch_id == user.branch_id)
        if user.branch_ids is not None:
            statement = statement.where(CashRegister.branch_id.in_(user.branch_ids))
        if user.cash_register_ids is not None:
            statement = statement.where(CashRegister.id.in_(user.cash_register_ids))
    if for_update:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    register = db.scalar(statement)
    if not register:
        raise CodedHTTPException(404, "Cash register not found", "CASH_REGISTER_NOT_FOUND")
    return register


def _latest_closed_session(db: Session, register_id: int) -> CashSession | None:
    return db.scalar(
        select(CashSession)
        .where(
            CashSession.register_id == register_id,
            CashSession.status == "closed",
        )
        .order_by(CashSession.closed_at.desc(), CashSession.id.desc())
        .limit(1)
    )


def open_or_get_cash_session(
    db: Session,
    register: CashRegister,
    *,
    actor_id: str,
) -> tuple[CashSession, bool]:
    session = db.scalar(
        select(CashSession)
        .where(
            CashSession.register_id == register.id,
            CashSession.status == "open",
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if session:
        return session, False

    previous = _latest_closed_session(db, register.id)
    session = CashSession(
        business_id=register.business_id,
        branch_id=register.branch_id,
        register_id=register.id,
        previous_session_id=previous.id if previous else None,
        opening_amount=cash_money(previous.retained_fund_amount if previous else 0),
        opened_by=actor_id,
        version=1,
    )
    db.add(session)
    db.flush()
    return session, True


def checkout_register(db: Session, user: AuthContext, order: Order, register_id: int | None, *,
                      for_update: bool = False, allow_deferred: bool = False) -> int | None:
    if order.checkout_register_id is not None:
        if register_id is not None and register_id != order.checkout_register_id:
            raise CodedHTTPException(409, "La cuenta se envió a otra caja.", "CHECKOUT_REGISTER_MISMATCH")
        register_id = order.checkout_register_id
    if register_id is None and (user.cash_register_ids is not None or allow_deferred):
        options = select(CashRegister.id).where(
            CashRegister.branch_id == order.branch_id, CashRegister.business_id == order.business_id,
            CashRegister.active.is_(True), CashRegister.archived_at.is_(None),
        )
        if user.cash_register_ids is not None:
            options = options.where(CashRegister.id.in_(user.cash_register_ids))
        available = list(db.scalars(options.limit(2)))
        if not available:
            raise CodedHTTPException(403, "No tienes una caja asignada en esta sucursal.", "CASH_REGISTER_FORBIDDEN")
        if len(available) != 1:
            if allow_deferred:
                return None
            raise CodedHTTPException(409, "Selecciona una de tus cajas asignadas.", "CASH_REGISTER_AMBIGUOUS")
        register_id = available[0]
    if register_id is not None:
        register = scoped_cash_register(db, user, register_id, for_update=for_update)
        if register.branch_id != order.branch_id or not register.active or register.archived_at is not None:
            raise CodedHTTPException(422, "Caja no disponible en esta sucursal.", "CASH_REGISTER_INVALID")
    return register_id


def payment_register_scope(db: Session, user: AuthContext, order: Order,
                           cash_session_id: int | None, register_id: int | None) -> int | None:
    if cash_session_id is not None:
        candidate_register_id = db.scalar(
            select(CashSession.register_id).where(
                CashSession.id == cash_session_id,
                CashSession.business_id == order.business_id,
                CashSession.branch_id == order.branch_id,
            )
        )
        if candidate_register_id is None:
            raise CodedHTTPException(
                422,
                "Cash period is not available for this branch",
                "CASH_SESSION_INVALID",
            )
        if register_id is not None and candidate_register_id != register_id:
            raise CodedHTTPException(
                422,
                "Cash period does not belong to the selected register",
                "CASH_SESSION_REGISTER_MISMATCH",
            )
        register_id = candidate_register_id
    return checkout_register(db, user, order, register_id)


def resolve_payment_cash_session(
    db: Session,
    user: AuthContext,
    order: Order,
    *,
    cash_session_id: int | None,
    register_id: int | None,
) -> CashSession:
    register_id = payment_register_scope(db, user, order, cash_session_id, register_id)
    if cash_session_id is not None:
        register = lock_cash_register(
            db,
            business_id=order.business_id,
            branch_id=order.branch_id,
            register_id=register_id,
        )
        session = db.scalar(
            select(CashSession)
            .where(
                CashSession.id == cash_session_id,
                CashSession.register_id == register.id,
                CashSession.status == "open",
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not session:
            raise CodedHTTPException(
                422,
                "Cash period is no longer open",
                "CASH_SESSION_CLOSED",
            )
        return session

    if register_id is None:
        # Serialize automatic attribution at branch level. A payment may only
        # choose a period implicitly when there is at most one open period.
        _lock_branch(db, order.business_id, order.branch_id)
        open_sessions = list(
            db.scalars(
                select(CashSession.register_id)
                .join(CashRegister, CashRegister.id == CashSession.register_id)
                .where(
                    CashSession.business_id == order.business_id,
                    CashSession.branch_id == order.branch_id,
                    CashSession.status == "open",
                    CashRegister.active.is_(True),
                )
                .order_by(CashSession.id)
            )
        )
        if len(open_sessions) > 1:
            raise CodedHTTPException(
                409,
                "Select a cash register because this branch has multiple open periods",
                "CASH_REGISTER_AMBIGUOUS",
            )
        if open_sessions:
            register_id = open_sessions[0]

    register = lock_cash_register(
        db,
        business_id=order.business_id,
        branch_id=order.branch_id,
        register_id=register_id,
    )
    session, _ = open_or_get_cash_session(db, register, actor_id=user.user_id)
    return session


def assert_cash_period(session: CashSession | None, expected_session_id: int | None, *, provided: bool) -> None:
    """An ID and a version protect different races, including a new period at v1."""
    if provided and (session.id if session else None) != expected_session_id:
        raise CodedHTTPException(409, "Cash period changed on another terminal", "CASH_CUT_STALE")


def movement_method(movement: CashMovement) -> str:
    # All legacy manual operations affect physical cash. Only a linked refund
    # has an explicitly validated method; do not reinterpret historical entries.
    if movement.movement_type == "refund" and movement.order_id is not None:
        return movement.payment_method or "cash"
    return "cash"


def movement_signed_amount(movement: CashMovement) -> Decimal:
    amount = cash_money(movement.amount)
    return amount if movement.movement_type == "income" else -amount


def method_group(method: str) -> str:
    return "cash" if method == "cash" else "card" if method == "card" else "transfer"


def cash_reconciliation(db: Session, session: CashSession) -> dict:
    payment_rows = db.execute(
        select(Payment.method, func.coalesce(func.sum(Payment.amount), 0))
        .where(
            Payment.cash_session_id == session.id,
            Payment.status == "confirmed",
        )
        .group_by(Payment.method)
    ).all()
    payment_totals = {
        method: cash_money(amount)
        for method, amount in payment_rows
    }
    movements = list(
        db.scalars(
            select(CashMovement).where(
                CashMovement.cash_session_id == session.id,
                CashMovement.movement_type.in_(MANUAL_MOVEMENT_TYPES),
            )
        )
    )
    cash_expected = cash_money(session.opening_amount) + payment_totals.get(
        "cash",
        Decimal("0"),
    )
    card_expected = payment_totals.get("card", Decimal("0"))
    transfer_expected = cash_money(
        sum(
            (payment_totals.get(method, Decimal("0")) for method in TRANSFER_METHODS),
            Decimal("0"),
        )
    )
    cash_activity = cash_money(session.opening_amount) > 0 or "cash" in payment_totals
    card_activity = "card" in payment_totals
    for movement in movements:
        group = method_group(movement_method(movement))
        signed = movement_signed_amount(movement)
        if group == "cash":
            cash_expected += signed
            cash_activity = True
        elif group == "card":
            card_expected += signed
            card_activity = True
        else:
            transfer_expected += signed
    return {
        "cash_expected": cash_money(cash_expected),
        "card_expected": cash_money(card_expected),
        "transfer_expected": transfer_expected,
        "payment_count": sum(1 for amount in payment_totals.values() if amount != 0),
        "movement_count": len(movements),
        "has_activity": bool(payment_totals or movements),
        "has_cash_activity": cash_activity,
        "has_card_activity": card_activity,
    }


def pending_orders_snapshot(
    db: Session,
    *,
    business_id: int,
    branch_id: int,
    before: datetime,
    register_id: int,
) -> list[dict]:
    orders = list(
        db.scalars(
            select(Order)
            .where(
                Order.business_id == business_id,
                Order.branch_id == branch_id,
                Order.status.not_in(["draft", "cancelled"]),
                Order.created_at <= before,
                or_(Order.checkout_register_id.is_(None), Order.checkout_register_id == register_id),
                Order.total > 0,
            )
            .order_by(Order.created_at, Order.id)
        )
    )
    if not orders:
        return []
    paid_rows = db.execute(
        select(Payment.order_id, func.coalesce(func.sum(Payment.amount), 0))
        .where(
            Payment.order_id.in_([order.id for order in orders]),
            Payment.status == "confirmed",
        )
        .group_by(Payment.order_id)
    ).all()
    paid_by_order = {
        order_id: cash_money(amount)
        for order_id, amount in paid_rows
    }
    snapshot: list[dict] = []
    for order in orders:
        total = cash_money(order.total)
        paid = paid_by_order.get(order.id, Decimal("0"))
        if paid >= total:
            continue
        snapshot.append(
            {
                "id": order.id,
                "number": order.number,
                "folio": order.folio,
                "status": order.status,
                "payment_status": order.payment_status,
                "total": float(total),
                "paid": float(paid),
                "balance": float(cash_money(total - paid)),
                "created_at": order.created_at.isoformat(),
            }
        )
    return snapshot


def normalize_denominations(
    denominations: dict[str, int] | None,
    cash_counted: Decimal,
) -> dict[str, int] | None:
    if denominations is None:
        return None
    normalized: dict[str, int] = {}
    total = Decimal("0")
    for raw_value, count in denominations.items():
        try:
            denomination = Decimal(str(raw_value))
        except Exception as exc:
            raise CodedHTTPException(
                422,
                f"Unsupported cash denomination: {raw_value}",
                "CASH_CUT_INVALID_DENOMINATION",
            ) from exc
        if denomination not in DENOMINATION_LABELS:
            raise CodedHTTPException(
                422,
                f"Unsupported cash denomination: {raw_value}",
                "CASH_CUT_INVALID_DENOMINATION",
            )
        label = DENOMINATION_LABELS[denomination]
        if label in normalized:
            raise CodedHTTPException(
                422,
                f"Cash denomination was supplied more than once: {raw_value}",
                "CASH_CUT_INVALID_DENOMINATION",
            )
        normalized[label] = count
        total += denomination * count
    if cash_money(total) != cash_money(cash_counted):
        raise CodedHTTPException(
            422,
            "Cash denomination total must equal the counted cash amount",
            "CASH_CUT_DENOMINATION_MISMATCH",
        )
    return normalized


def close_cash_cut(
    db: Session,
    user: AuthContext,
    register: CashRegister,
    payload: CashCutCreate,
) -> tuple[CashSession, CashSession]:
    session = db.scalar(
        select(CashSession)
        .where(
            CashSession.register_id == register.id,
            CashSession.status == "open",
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    assert_cash_period(session, payload.expected_session_id, provided="expected_session_id" in payload.model_fields_set)
    if session is None:
        if payload.expected_version != 0:
            raise CodedHTTPException(
                409,
                "Cash period changed on another terminal",
                "CASH_CUT_STALE",
            )
        session, _ = open_or_get_cash_session(db, register, actor_id=user.user_id)
    elif session.version != payload.expected_version:
        raise CodedHTTPException(
            409,
            "Cash period changed on another terminal",
            "CASH_CUT_STALE",
        )

    reconciliation = cash_reconciliation(db, session)
    if not reconciliation["has_activity"]:
        raise CodedHTTPException(
            409,
            "No sales or cash movements were recorded in this period",
            "CASH_CUT_NO_ACTIVITY",
        )

    now = utcnow()
    pending_orders = pending_orders_snapshot(
        db,
        business_id=session.business_id,
        branch_id=session.branch_id,
        before=now,
        register_id=register.id,
    )
    if pending_orders and not payload.ignore_pending_orders:
        raise CodedHTTPException(
            409,
            "Pending orders must be paid or explicitly ignored before closing the cut",
            "CASH_CUT_PENDING_ORDERS",
        )
    if pending_orders and not user.has_role("superadmin", "owner", "manager", "cashier"):
        raise CodedHTTPException(
            403,
            "This role cannot ignore pending orders",
            "CASH_CUT_OVERRIDE_FORBIDDEN",
        )

    cash_counted = cash_money(payload.cash_counted)
    if not reconciliation["has_cash_activity"] and cash_counted != 0:
        raise CodedHTTPException(422, "Cash count is not applicable for this period", "CASH_CUT_CASH_NOT_APPLICABLE")
    retained_fund = cash_money(payload.retained_fund)
    if retained_fund > cash_counted:
        raise CodedHTTPException(
            422,
            "Retained fund cannot exceed counted cash",
            "CASH_CUT_INVALID_RETAINED_FUND",
        )
    denominations = normalize_denominations(payload.denominations, cash_counted)

    card_expected = reconciliation["card_expected"]
    if reconciliation["has_card_activity"] and payload.card_counted is None:
        raise CodedHTTPException(
            422,
            "Counted card payments are required for this period",
            "CASH_CUT_CARD_COUNT_REQUIRED",
        )
    card_counted = cash_money(payload.card_counted)
    if not reconciliation["has_card_activity"] and card_counted != 0:
        raise CodedHTTPException(
            422,
            "Card count is not applicable because this period has no card payments",
            "CASH_CUT_CARD_NOT_APPLICABLE",
        )

    cash_expected = reconciliation["cash_expected"]
    transfer_expected = reconciliation["transfer_expected"]
    cash_difference = cash_money(cash_counted - cash_expected)
    card_difference = cash_money(card_counted - card_expected)
    total_expected = cash_money(cash_expected + card_expected + transfer_expected)
    total_difference = cash_money(cash_difference + card_difference)
    result = (
        "balanced"
        if total_difference == 0
        else "surplus"
        if total_difference > 0
        else "shortage"
    )
    display_name = actor_display_name(
        db,
        user,
        business_id=session.business_id,
        branch_id=session.branch_id,
    )

    session.expected_amount = cash_expected
    session.declared_amount = cash_counted
    session.difference = cash_difference
    session.card_expected_amount = card_expected
    session.card_declared_amount = card_counted
    session.card_difference = card_difference
    session.transfer_expected_amount = transfer_expected
    session.total_expected_amount = total_expected
    session.total_difference = total_difference
    session.retained_fund_amount = retained_fund
    session.cash_withdrawn_amount = cash_money(cash_counted - retained_fund)
    session.result = result
    session.denominations = denominations
    session.pending_orders_snapshot = pending_orders
    session.pending_orders_ignored = bool(pending_orders and payload.ignore_pending_orders)
    session.pending_orders_override_by = user.user_id if session.pending_orders_ignored else None
    session.pending_orders_override_at = now if session.pending_orders_ignored else None
    session.actor_display_name = display_name
    session.status = "closed"
    session.closed_at = now
    session.closed_by = user.user_id
    session.close_notes = payload.note
    session.version += 1
    db.flush()

    next_session = CashSession(
        business_id=session.business_id,
        branch_id=session.branch_id,
        register_id=session.register_id,
        previous_session_id=session.id,
        opening_amount=retained_fund,
        opened_by=user.user_id,
        version=1,
    )
    db.add(next_session)
    db.flush()
    return session, next_session


def cut_preview(db: Session, register: CashRegister) -> dict:
    session = db.scalar(
        select(CashSession).where(
            CashSession.register_id == register.id,
            CashSession.status == "open",
        )
    )
    previous = _latest_closed_session(db, register.id)
    if session:
        reconciliation = cash_reconciliation(db, session)
        opening_amount = cash_money(session.opening_amount)
        started_at = session.opened_at
        session_id = session.id
        version = session.version
    else:
        reconciliation = {
            "transfer_expected": Decimal("0"),
            "has_card_activity": False,
            "has_cash_activity": cash_money(previous.retained_fund_amount if previous else 0) > 0,
        }
        opening_amount = cash_money(previous.retained_fund_amount if previous else 0)
        started_at = previous.closed_at if previous else None
        session_id = None
        version = 0
    pending_orders = pending_orders_snapshot(
        db,
        business_id=register.business_id,
        branch_id=register.branch_id,
        before=utcnow(),
        register_id=register.id,
    )
    return {
        "register": {
            "id": register.id,
            "branch_id": register.branch_id,
            "name": register.name,
            "is_default": register.is_default,
        },
        "session_id": session_id,
        "version": version,
        "period_started_at": started_at,
        "opening_fund": float(opening_amount),
        "has_cash_activity": reconciliation["has_cash_activity"],
        "has_card_activity": reconciliation["has_card_activity"],
        "transfer_expected_amount": float(reconciliation["transfer_expected"]),
        "pending_orders": pending_orders,
        "pending_order_count": len(pending_orders),
    }


def _session_result(session: CashSession) -> str:
    if session.result:
        return session.result
    difference = cash_money(session.total_difference if session.total_difference is not None else session.difference)
    if difference == 0:
        return "balanced"
    return "surplus" if difference > 0 else "shortage"


def reconciliation_state(session: CashSession) -> dict:
    # Unknown historical counts stay unknown; never infer a card count of zero.
    differences = [cash_money(difference) for counted, difference in (
        (session.declared_amount, session.difference),
        (session.card_declared_amount, session.card_difference),
    ) if counted is not None and difference is not None]
    positive, negative = any(value > 0 for value in differences), any(value < 0 for value in differences)
    status = "mixed" if positive and negative else "surplus" if positive else "shortage" if negative else "balanced"
    return {"reconciliation_status": status, "has_discrepancy": positive or negative}


def reconciliation_expressions():
    cash_diff = case((and_(CashSession.declared_amount.is_not(None), CashSession.difference.is_not(None)), CashSession.difference), else_=0)
    card_diff = case((and_(CashSession.card_declared_amount.is_not(None), CashSession.card_difference.is_not(None)), CashSession.card_difference), else_=0)
    positive, negative = or_(cash_diff > 0, card_diff > 0), or_(cash_diff < 0, card_diff < 0)
    return case((and_(positive, negative), "mixed"), (positive, "surplus"), (negative, "shortage"), else_="balanced"), or_(positive, negative)


def financial_summary(order: Order, collected: Decimal, refunded: Decimal) -> dict:
    collected, refunded = cash_money(collected), cash_money(refunded)
    net = cash_money(collected - refunded)
    if order.status == "cancelled":
        status = "refunded" if collected > 0 and net == 0 else "refund_not_recorded" if net > 0 else "voided"
    else:
        status = "paid" if collected >= cash_money(order.total) else "partial" if collected > 0 else "pending"
    return {"collected": float(collected), "refunded": float(refunded), "net_collected": float(net),
            "refundable": float(max(net, Decimal("0"))), "status": status,
            **({"overpayment_amount": float(max(Decimal("0"), net - cash_money(order.total)))
                if order.delivery_fee_status != "pending_quote" else 0.0} if order.status != "cancelled" else {})}


def order_refunds(db: Session, order: Order) -> list[dict]:
    rows = db.execute(select(CashMovement, CashSession, CashRegister).join(
        CashSession, CashSession.id == CashMovement.cash_session_id,
    ).join(CashRegister, CashRegister.id == CashSession.register_id).where(
        CashMovement.order_id == order.id, CashMovement.movement_type == "refund",
        CashSession.business_id == order.business_id, CashSession.branch_id == order.branch_id,
    ).order_by(CashMovement.created_at, CashMovement.id)).all()
    # Store register identity in the refund audit; current names are only a
    # fallback for rows without that snapshot, as for original payments.
    names = {}
    if rows:
        for event in db.scalars(select(AuditEvent).where(
            AuditEvent.business_id == order.business_id, AuditEvent.branch_id == order.branch_id,
            AuditEvent.entity_type == "cash_movement", AuditEvent.action == "cash.refund_created",
            AuditEvent.entity_id.in_([str(row[0].id) for row in rows]),
        ).order_by(AuditEvent.id)):
            names.setdefault(event.entity_id, (event.payload or {}).get("register_name"))
    return [{"id": movement.id, "method": movement_method(movement), "amount": float(cash_money(movement.amount)),
        "signed_amount": float(movement_signed_amount(movement)), "order_id": order.id, "register_id": register.id,
        "register_name": names.get(str(movement.id)) or register.name, "session_id": session.id, "note": movement.note,
        "created_by": actor_name_by_id(db, movement.created_by, business_id=order.business_id, branch_id=order.branch_id),
        "created_at": movement.created_at} for movement, session, register in rows]


def cut_history_creators(db: Session, authorized_cuts: Select, branch: Branch) -> list[dict[str, str]]:
    # Use the latest closed cut per actor so name changes do not duplicate options.
    ranked = authorized_cuts.with_only_columns(
        CashSession.closed_by.label("actor_id"),
        CashSession.actor_display_name.label("name"),
        func.row_number().over(
            partition_by=CashSession.closed_by,
            order_by=(CashSession.closed_at.desc().nulls_last(), CashSession.id.desc()),
        ).label("position"),
    ).where(CashSession.closed_by.is_not(None), CashSession.closed_by != "").subquery()
    creators = []
    for actor_id, name in db.execute(select(ranked.c.actor_id, ranked.c.name).where(ranked.c.position == 1)):
        name = name or actor_name_by_id(db, actor_id, business_id=branch.business_id, branch_id=branch.id)
        creators.append({"id": actor_id, "name": name})
    return sorted(creators, key=lambda creator: (creator["name"].casefold(), creator["id"]))


def cut_history_item(
    db: Session,
    session: CashSession,
    register: CashRegister,
) -> dict:
    total_expected = cash_money(session.total_expected_amount)
    if session.result is None:
        total_expected = cash_money(
            session.expected_amount
            + session.card_expected_amount
            + session.transfer_expected_amount
        )
    display_name = session.actor_display_name or actor_name_by_id(
        db,
        session.closed_by,
        business_id=session.business_id,
        branch_id=session.branch_id,
    )
    return {
        "id": session.id,
        "number": session.id,
        "branch_id": session.branch_id,
        "register": {"id": register.id, "name": register.name},
        "created_by": display_name,
        "created_by_id": session.closed_by,
        "result": _session_result(session),
        **reconciliation_state(session),
        "total_expected_amount": float(total_expected),
        "retained_fund_amount": float(cash_money(session.retained_fund_amount)),
        "closed_at": session.closed_at,
    }


def cash_cut_detail(
    db: Session,
    session: CashSession,
    register: CashRegister,
) -> dict:
    payments = db.execute(
        select(Payment, Order.number, Order.folio)
        .join(Order, Order.id == Payment.order_id)
        .where(
            Payment.cash_session_id == session.id,
            Payment.status == "confirmed",
            Order.business_id == session.business_id,
            Order.branch_id == session.branch_id,
        )
        .order_by(Payment.received_at, Payment.id)
    ).all()
    movements = list(
        db.scalars(
            select(CashMovement)
            .where(
                CashMovement.cash_session_id == session.id,
                CashMovement.movement_type.in_(MANUAL_MOVEMENT_TYPES),
            )
            .order_by(CashMovement.created_at, CashMovement.id)
        )
    )
    transactions = {"cash": [], "card": [], "transfer": []}
    for payment, order_number, order_folio in payments:
        group = (
            "cash"
            if payment.method == "cash"
            else "card"
            if payment.method == "card"
            else "transfer"
        )
        transactions[group].append(
            {
                "id": payment.id,
                "kind": "payment",
                "method": payment.method,
                "amount": float(cash_money(payment.amount)),
                "signed_amount": float(cash_money(payment.amount)),
                "order_id": payment.order_id,
                "order_number": order_number,
                "order_folio": order_folio,
                "reference": payment.external_reference,
                "note": payment.note,
                "created_by": actor_name_by_id(
                    db,
                    payment.created_by,
                    business_id=session.business_id,
                    branch_id=session.branch_id,
                ),
                "created_at": payment.received_at,
            }
        )
    order_identities = {row.id: row for row in db.scalars(select(Order).where(
        Order.id.in_([movement.order_id for movement in movements if movement.order_id is not None]),
        Order.business_id == session.business_id, Order.branch_id == session.branch_id,
    ))} if any(movement.order_id is not None for movement in movements) else {}
    for movement in movements:
        identity = order_identities.get(movement.order_id)
        transactions[method_group(movement_method(movement))].append(
            {
                "id": movement.id,
                "kind": "refund" if movement.movement_type == "refund" else "movement",
                "method": movement_method(movement),
                "movement_type": movement.movement_type,
                "amount": float(cash_money(movement.amount)),
                "signed_amount": float(movement_signed_amount(movement)),
                "order_id": identity.id if identity else None,
                "order_number": identity.number if identity else None,
                "order_folio": identity.folio if identity else None,
                "note": movement.note,
                "created_by": actor_name_by_id(
                    db,
                    movement.created_by,
                    business_id=session.business_id,
                    branch_id=session.branch_id,
                ),
                "created_at": movement.created_at,
            }
        )

    history = cut_history_item(db, session, register)
    total_expected = cash_money(history["total_expected_amount"])
    total_difference = cash_money(
        session.total_difference if session.total_difference is not None else session.difference
    )
    return {
        **history,
        "status": session.status,
        "previous_session_id": session.previous_session_id,
        "period_started_at": session.opened_at,
        "opening_amount": float(cash_money(session.opening_amount)),
        "cash_withdrawn_amount": float(cash_money(session.cash_withdrawn_amount)),
        "total_expected_amount": float(total_expected),
        "total_difference": float(total_difference),
        "denominations": session.denominations,
        "pending_orders": session.pending_orders_snapshot or [],
        "pending_orders_ignored": session.pending_orders_ignored,
        "pending_orders_override_at": session.pending_orders_override_at,
        "notes": session.close_notes,
        "methods": [
            {
                "key": "cash",
                "label": "Efectivo",
                "counted": float(cash_money(session.declared_amount)) if session.declared_amount is not None else None,
                "expected": float(cash_money(session.expected_amount)),
                "difference": float(cash_money(session.difference)) if session.difference is not None else None,
                "transactions": transactions["cash"],
            },
            {
                "key": "card",
                "label": "Tarjeta",
                "counted": float(cash_money(session.card_declared_amount)) if session.card_declared_amount is not None else None,
                "expected": float(cash_money(session.card_expected_amount)),
                "difference": float(cash_money(session.card_difference)) if session.card_difference is not None else None,
                "transactions": transactions["card"],
            },
            {
                "key": "transfer",
                "label": "Transferencias",
                "counted": None,
                "expected": float(cash_money(session.transfer_expected_amount)),
                "difference": None,
                "transactions": transactions["transfer"],
            },
        ],
    }
