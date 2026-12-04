from __future__ import annotations

import csv
import io
import json
import os
import hashlib
import secrets
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Header, HTTPException, Query, Request, Response, UploadFile
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, selectinload
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from .order_editing import delivery_service, edit_order_details, order_edit_policy
from .agent_order_changes import attach_recent_agent_order_changes
from .order_folios import parse_order_folio
from .table_lifecycle import active_table_clause, ensure_tables_active, ensure_tables_archivable, lock_rows, lock_tables
from .product_access import POS_MODULES, POS_PLAN, full_pos_modules
from .branch_catalog_copy import CatalogCopy, independent_photos, lock_branches
from .integration_package import integration_package
from .agent_context import agent_context
from .agent_checkout import (AGENT_SOURCES, ensure_dispatch, ensure_request_upload, payment_request, ready_event,
    reject_agent_order_change, requests_for_order, review_request, serialize_request)
from .credential_operations import issuance_fingerprint, issuance_record, operation_scope, validate_operation_key

from .auth import (
    AuthContext,
    order_access_filters,
    IntegrationAuthContext,
    ensure_branch_scope,
    ensure_business_scope,
    get_authenticated_identity,
    get_current_user,
    hash_integration_token,
    require_integration_token,
    require_integration_scope,
    require_roles,
    require_active_scope,
)
from .cash_service import (
    REFUND_METHODS,
    checkout_register,
    payment_register_scope,
    assert_cash_period,
    actor_display_name,
    actor_name_by_id,
    cash_cut_detail,
    cash_reconciliation,
    cash_money,
    financial_summary,
    movement_method,
    movement_signed_amount,
    order_refunds,
    reconciliation_expressions,
    close_cash_cut,
    cut_history_creators,
    cut_history_item,
    cut_preview,
    lock_cash_register,
    open_or_get_cash_session,
    scoped_cash_register,
)
from .config import get_settings
from .database import get_db
from .catalog_availability import product_selection_unavailable_reason, selection_unavailable_reason, set_product_availability, sync_variant_availability
from .agent_contracts import RestaurantContext
from .agent_menu_pdf import menu_pdf_filename
from .dashboard_report import dashboard_report
from .errors import CodedHTTPException
from .command_revisions import effective_ticket_context, effective_ticket_items
from .models import (
    AuditEvent,
    Branch,
    BranchPreference,
    Business,
    CashMovement,
    CashRegister,
    CashSession,
    Category,
    ComboItem,
    Courier,
    DeliveryAssignment,
    DiningArea,
    IdempotencyRecord,
    IntegrationCredential,
    IntegrationEvent,
    Invitation,
    InventoryItem,
    KitchenTicket,
    Membership,
    Modifier,
    ModifierGroup,
    ModuleEntitlement,
    Order,
    OrderItem,
    Payment,
    PaymentAllocation,
    PaymentEvidence,
    Product,
    ProductModifierGroup,
    ProductVariant,
    Promotion,
    PromotionTarget,
    RecipeItem,
    Reservation,
    ReservationTable,
    RestaurantTable,
    StockMovement,
    StaffMember,
    StaffMemberBranch,
    utcnow,
)
from .realtime import hub
from .schemas import (
    AddOrderItem,
    ArchiveRequest,
    AreaArchiveRequest,
    AreaCreate,
    AreaUpdate,
    AdditionalBranchCreate,
    BranchMenuCopy,
    BranchUpdate,
    BusinessCreate,
    BusinessUpdate,
    CashCutCreate,
    CashMovementCreate,
    CashRegisterMovementCreate,
    CashSessionClose,
    CashSessionOpen,
    CategoryCreate,
    CategoryOrderUpdate,
    CategoryUpdate,
    ComboReplace,
    CourierCreate,
    DeliveryAssign,
    DeliveryTransition,
    EvidenceReview,
    IngredientCreate,
    IngredientUpdate,
    InventoryItemCreate,
    IntegrationEvidenceCreate,
    IntegrationCredentialCreate,
    InvitationAccept,
    InvitationCreate,
    LegacyDraftCreate,
    MembershipUpdate,
    ModifierCreate,
    ModifierGroupCreate,
    ModifierGroupOrderUpdate,
    ModifierGroupUpdate,
    ModifierUpdate,
    OrderCommand,
    TableCheckoutStart,
    OrderCancel,
    OrderCreate,
    OrderItemBatch,
    OrderItemRevision,
    OrderPatch,
    OrderTransition,
    PaymentCreate,
    ProductCreate,
    ProductAvailabilityUpdate,
    ProductModifierGroupsReplace,
    ProductOrderUpdate,
    ProductUpdate,
    ProductVariantCreate,
    ProductVariantUpdate,
    PromotionCreate,
    PromotionUpdate,
    PublicOrderCreate,
    PublicReservationCreate,
    RecipeReplace,
    RegisterCreate,
    RegisterSettingsUpdate,
    RestaurantOnboardingCreate,
    ReservationCreate,
    ReservationUpdate,
    SplitPreview,
    StockAdjustment,
    TableCreate,
    TableCheckoutPayment,
    TableUpdate,
    KitchenCommandAction,
    TicketTransition,
)
from .security_audit import cash_audit_snapshot, cash_cut_audit_snapshot, order_identity_snapshot
from .services import (
    ORDER_TRANSITIONS,
    active_order_items,
    add_order_item,
    add_payment,
    apply_order_item_revisions,
    append_order_item_batch,
    assert_version,
    assert_command_version,
    audit,
    available_tables,
    build_order_item,
    cash_session_expected,
    complete_kitchen_command,
    confirm_order,
    create_integration_event,
    create_order,
    create_reservation,
    ensure_no_open_payment_evidence,
    get_idempotent_response,
    load_order,
    money,
    parse_legacy_items,
    product_capacity,
    promotion_is_active,
    recalculate_order,
    reopen_kitchen_command,
    reopen_table_checkout,
    save_idempotent_response,
    send_order_to_kitchen,
    serialize_order,
    start_table_checkout,
    pay_table_checkout,
    split_amounts,
    transition_order,
)
from .settings_api import router as settings_router
from .agent_settings import router as agent_router, menu_images, set_menu_images, writable as writable_agent, cleanup_unreferenced
from .device_api import router as device_router
from .pos_printing_api import router as pos_printing_router
from .pos_printing import checkout_receipt_context
from .settings_service import (
    archive_area,
    archive_register,
    effective_roles,
    get_or_create_branch_settings,
    get_or_create_primary_schedule,
)
from .storage import analyze_payment_image, delete_private_file, load_private_file, store_private_file
import httpx
from PIL import Image, UnidentifiedImageError


api = APIRouter(prefix="/api/v1")
legacy = APIRouter(prefix="/api")
from .agent_input_media import router as agent_input_media_router
api.include_router(agent_input_media_router)
api.include_router(settings_router)
api.include_router(agent_router)
api.include_router(device_router)
api.include_router(pos_printing_router)
from .password_resets import router as password_reset_router, reset_capabilities
from .staff_email import router as staff_email_router
api.include_router(staff_email_router)
api.include_router(password_reset_router)


def cash_request_digest(payload) -> str:
    values = payload.model_dump()
    # Omitted is legacy compatibility; explicit null means no period existed.
    values["_period_guard_provided"] = "expected_session_id" in payload.model_fields_set
    return hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":"),
        default=lambda value: format(cash_money(value), ".2f")).encode()).hexdigest()


def replay_cash_request(db: Session, scope: str, key: str, business_id: int, digest: str) -> dict | None:
    response = get_idempotent_response(db, scope, key, business_id)
    if response is None:
        return None
    if "request_digest" not in response:
        # Prior cash operations stored only their response. They remain replayable
        # without executing a second write; no hash can be invented for them.
        return response
    if response["request_digest"] != digest:
        raise CodedHTTPException(409, "Idempotency-Key was already used with a different request", "CASH_IDEMPOTENCY_CONFLICT")
    return response["result"]


def save_cash_request(db: Session, scope: str, key: str, business_id: int, digest: str, result: dict) -> None:
    save_idempotent_response(db, scope, key, business_id, {"request_digest": digest, "result": result})


def catalog_error(status_code: int, detail: str, code: str) -> CodedHTTPException:
    return CodedHTTPException(status_code=status_code, detail=detail, code=code)


def scoped_catalog_entity(db: Session, user: AuthContext, model, entity_id: int, *, for_update: bool = False):
    statement = select(model).where(model.id == entity_id)
    if not user.is_superadmin:
        statement = statement.where(model.business_id == user.business_id)
        if user.branch_id is not None:
            statement = statement.where(model.branch_id == user.branch_id)
        elif user.branch_ids is not None:
            statement = statement.where(model.branch_id.in_(user.branch_ids))
    if for_update:
        return next(iter(lock_rows(db, statement, model)), None)
    return db.scalar(statement)


def locked_pos_product(db: Session, user: AuthContext, product_id: int, *, include_archived: bool = False) -> Product:
    product = scoped_catalog_entity(db, user, Product, product_id, for_update=True)
    if product is None or (product.archived_at is not None and not include_archived):
        raise catalog_error(404, "No encontramos ese producto", "CATALOG_RESOURCE_NOT_FOUND")
    return product


def locked_variant_product(db: Session, user: AuthContext, variant: ProductVariant) -> Product:
    # Retain the variant routes' branch-scope check before taking the parent lock.
    parent = db.get(Product, variant.product_id)
    if parent is None:
        raise HTTPException(404, "Product not found")
    branch_for_user(db, user, parent.branch_id)
    parent = locked_pos_product(db, user, parent.id)
    db.refresh(variant)
    return parent


def scoped_area_for_user(
    db: Session,
    user: AuthContext,
    area_id: int,
    *,
    for_update: bool = False,
) -> DiningArea | None:
    statement = select(DiningArea).where(DiningArea.id == area_id)
    if not user.is_superadmin:
        if user.business_id is None:
            return None
        statement = statement.where(DiningArea.business_id == user.business_id)
        if user.branch_id is not None:
            statement = statement.where(DiningArea.branch_id == user.branch_id)
        elif user.branch_ids is not None:
            statement = statement.where(DiningArea.branch_id.in_(user.branch_ids))
    if for_update:
        return next(iter(lock_rows(db, statement, DiningArea)), None)
    return db.scalar(statement)


def scoped_table_for_user(
    db: Session,
    user: AuthContext,
    table_id: int,
    *,
    for_update: bool = False,
) -> RestaurantTable | None:
    statement = select(RestaurantTable).where(RestaurantTable.id == table_id)
    if not user.is_superadmin:
        if user.business_id is None:
            return None
        statement = statement.where(RestaurantTable.business_id == user.business_id)
        if user.branch_id is not None:
            statement = statement.where(RestaurantTable.branch_id == user.branch_id)
        elif user.branch_ids is not None:
            statement = statement.where(RestaurantTable.branch_id.in_(user.branch_ids))
    if for_update:
        return next(iter(lock_rows(db, statement, RestaurantTable)), None)
    return db.scalar(statement)


def scoped_order_for_user(
    db: Session,
    user: AuthContext,
    order_id: int,
    *,
    for_update: bool = False,
    kitchen: bool = False,
) -> Order:
    statement = (
        select(Order)
        .where(Order.id == order_id)
        .options(selectinload(Order.items))
    )
    if not user.is_superadmin:
        statement = statement.where(Order.business_id == user.business_id)
        if user.branch_id is not None:
            statement = statement.where(Order.branch_id == user.branch_id)
        elif user.branch_ids is not None:
            statement = statement.where(Order.branch_id.in_(user.branch_ids))
    if not kitchen:
        statement = statement.where(*order_access_filters(user))
    if for_update:
        if db.get_bind().dialect.name == "sqlite":
            # SQLite ignores FOR UPDATE: acquire its write lock before reading a version.
            db.execute(update(Order).where(statement.whereclause).values(updated_at=Order.updated_at).execution_options(synchronize_session=False))
        statement = statement.with_for_update().execution_options(populate_existing=True)
    order = db.scalar(statement)
    if not order:
        raise CodedHTTPException(404, "Order not found", "ORDER_NOT_FOUND")
    return order


FINAL_TABLE_ORDER_STATUSES = {"closed", "cancelled", "delivered"}
TABLE_ASSIGNMENT_LOCKED_STATUSES = {"dispatched", *FINAL_TABLE_ORDER_STATUSES}


def apply_order_table_assignment(
    db: Session,
    order: Order,
    target_table_id: int | None,
) -> list[RestaurantTable]:
    if target_table_id == order.table_id:
        return []
    if order.status in TABLE_ASSIGNMENT_LOCKED_STATUSES or order.table_released_at is not None:
        raise CodedHTTPException(
            409,
            "Table assignment can no longer be changed for this order",
            "ORDER_TABLE_ASSIGNMENT_LOCKED",
        )
    if target_table_id is not None and order.channel != "dine_in":
        raise CodedHTTPException(
            422,
            "Only dine-in orders can be assigned to a table",
            "TABLE_REQUIRES_DINE_IN_ORDER",
        )

    table_ids = {
        table_id
        for table_id in (order.table_id, target_table_id)
        if table_id is not None
    }
    tables = {table.id: table for table in lock_tables(db, table_ids, order.business_id, order.branch_id)}
    if len(tables) != len(table_ids):
        raise CodedHTTPException(
            422,
            "Table is not available for this order",
            "ORDER_TABLE_INVALID",
        )

    target_table = tables.get(target_table_id) if target_table_id is not None else None
    if target_table is not None:
        ensure_tables_active(db, [target_table])
        active_order_id = db.scalar(
            select(Order.id).where(
                Order.id != order.id,
                Order.business_id == order.business_id,
                Order.branch_id == order.branch_id,
                Order.table_id == target_table.id,
                Order.status.not_in(FINAL_TABLE_ORDER_STATUSES),
                Order.table_released_at.is_(None),
            ).limit(1)
        )
        if active_order_id is not None:
            raise CodedHTTPException(
                409,
                "Table already has an open order",
                "TABLE_ALREADY_HAS_OPEN_ORDER",
            )
        if target_table.status not in {"available", "reserved"}:
            raise CodedHTTPException(
                409,
                "Table is not available",
                "TABLE_NOT_AVAILABLE",
            )

    changed_tables: list[RestaurantTable] = []
    previous_table = tables.get(order.table_id) if order.table_id is not None else None
    if previous_table is not None:
        previous_table.status = "available"
        previous_table.version += 1
        changed_tables.append(previous_table)
    if target_table is not None:
        target_table.status = "occupied"
        target_table.version += 1
        changed_tables.append(target_table)
    order.table_id = target_table_id
    return changed_tables


def scoped_payment_evidence_for_user(
    db: Session,
    user: AuthContext,
    evidence_id: int,
    *,
    for_update: bool = False,
) -> PaymentEvidence:
    statement = (
        select(PaymentEvidence)
        .join(Order, Order.id == PaymentEvidence.order_id)
        .where(PaymentEvidence.id == evidence_id, *order_access_filters(user))
    )
    if not user.is_superadmin:
        statement = statement.where(Order.business_id == user.business_id)
        if user.branch_id is not None:
            statement = statement.where(Order.branch_id == user.branch_id)
        elif user.branch_ids is not None:
            statement = statement.where(Order.branch_id.in_(user.branch_ids))
    if for_update:
        statement = statement.with_for_update()
    evidence = db.scalar(statement)
    if not evidence:
        raise CodedHTTPException(
            404,
            "Payment evidence not found",
            "PAYMENT_EVIDENCE_NOT_FOUND",
        )
    return evidence


def scoped_branch_for_user(db: Session, user: AuthContext, branch_id: int) -> Branch:
    statement = select(Branch).where(Branch.id == branch_id, Branch.active.is_(True))
    if not user.is_superadmin:
        statement = statement.where(Branch.business_id == user.business_id)
        if user.branch_id is not None:
            statement = statement.where(Branch.id == user.branch_id)
        elif user.branch_ids is not None:
            statement = statement.where(Branch.id.in_(user.branch_ids))
    branch = db.scalar(statement)
    if not branch:
        raise CodedHTTPException(404, "Branch not found", "BRANCH_NOT_FOUND")
    return branch


MODULES = POS_MODULES

PRODUCT_IMAGE_MAX_BYTES = 5 * 1024 * 1024
PRODUCT_IMAGE_MIME_BY_FORMAT = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "WEBP": "image/webp",
}


def product_image_url(product: Product) -> str | None:
    if product.image_storage_path:
        version = int(product.updated_at.timestamp()) if product.updated_at else product.id
        return f"/api/v1/public/catalog/products/{product.id}/image?v={version}"
    return product.image_url


def validate_product_image(data: bytes, declared_content_type: str | None) -> tuple[str, str]:
    if declared_content_type not in PRODUCT_IMAGE_MIME_BY_FORMAT.values():
        raise HTTPException(status_code=415, detail="Usa una imagen JPEG, PNG o WebP")
    if not data:
        raise HTTPException(status_code=422, detail="La imagen está vacía")
    if len(data) > PRODUCT_IMAGE_MAX_BYTES:
        raise HTTPException(status_code=413, detail="La imagen no puede superar 5 MB")
    try:
        with Image.open(io.BytesIO(data)) as image:
            detected_format = image.format
            width, height = image.size
            image.verify()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="El archivo no contiene una imagen válida") from exc
    detected_mime = PRODUCT_IMAGE_MIME_BY_FORMAT.get(detected_format or "")
    if not detected_mime or detected_mime != declared_content_type:
        raise HTTPException(status_code=422, detail="El contenido de la imagen no coincide con su formato")
    if width < 64 or height < 64:
        raise HTTPException(status_code=422, detail="La imagen debe medir al menos 64 x 64 píxeles")
    extension = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}[detected_mime]
    return detected_mime, extension


def serialize_business(db: Session, business: Business) -> dict:
    return {
        "id": business.id,
        "slug": business.slug,
        "name": business.name,
        "status": business.status,
        "plan": POS_PLAN,
        "currency": business.currency,
        "timezone": business.timezone,
        "logo_url": business.logo_url,
        "phone": business.phone,
        "auto_accept_payment_evidence": business.auto_accept_payment_evidence,
        "auto_accept_limit": float(business.auto_accept_limit or 0),
        "modules": full_pos_modules(),
        "created_at": business.created_at,
        "updated_at": business.updated_at,
    }


def serialize_invitation(invitation: Invitation) -> dict:
    return {
        "id": invitation.id,
        "business_id": invitation.business_id,
        "branch_id": invitation.branch_id,
        "email": invitation.email,
        "role": invitation.role,
        "status": invitation.status,
        "expires_at": invitation.expires_at,
        "accepted_at": invitation.accepted_at,
        "created_at": invitation.created_at,
    }


def create_invitation_record(
    db: Session,
    user: AuthContext,
    business: Business,
    email: str,
    role: str,
    branch_id: int | None = None,
) -> tuple[Invitation, str]:
    normalized_email = email.strip().lower()
    for pending in db.scalars(
        select(Invitation).where(
            Invitation.business_id == business.id,
            Invitation.email == normalized_email,
            Invitation.status == "pending",
        )
    ):
        pending.status = "superseded"
    raw_token = secrets.token_urlsafe(36)
    invitation = Invitation(
        business_id=business.id,
        branch_id=branch_id,
        email=normalized_email,
        role=role,
        token_hash=hashlib.sha256(raw_token.encode()).hexdigest(),
        expires_at=utcnow() + timedelta(days=7),
        created_by=user.user_id,
    )
    db.add(invitation)
    db.flush()
    audit(
        db,
        user,
        "invitation.created",
        "invitation",
        invitation.id,
        business.id,
        {"email": normalized_email, "role": role},
    )
    return invitation, raw_token


async def deliver_invitation(invitation: Invitation, raw_token: str) -> dict:
    settings = get_settings()
    delivery_status = "not_configured"
    redirect_url = f"{settings.invite_redirect_url}?token={raw_token}"
    if settings.supabase_url and settings.supabase_service_role_key:
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                response = await client.post(
                    f"{settings.supabase_url.rstrip('/')}/auth/v1/invite",
                    headers={
                        "apikey": settings.supabase_service_role_key,
                        "Authorization": f"Bearer {settings.supabase_service_role_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "email": invitation.email,
                        "redirect_to": redirect_url,
                        "data": {
                            "impulsa_invitation_id": invitation.id,
                            "business_id": invitation.business_id,
                        },
                    },
                )
                response.raise_for_status()
                delivery_status = "sent"
        except httpx.HTTPError:
            delivery_status = "failed"
    result = {**serialize_invitation(invitation), "delivery_status": delivery_status}
    if settings.is_development:
        result["development_accept_url"] = redirect_url
    return result


def serialize_branch(branch: Branch) -> dict:
    return {
        "id": branch.id,
        "business_id": branch.business_id,
        "slug": branch.slug,
        "name": branch.name,
        "address": branch.address,
        "phone": branch.phone,
        "opening_hours": branch.opening_hours,
        "accepted_payment_methods": branch.accepted_payment_methods,
        "delivery_enabled": branch.delivery_enabled,
        "takeaway_enabled": branch.takeaway_enabled,
        "delivery_fee": float(branch.delivery_fee or 0),
        "yape_number": branch.yape_number,
        "plin_number": branch.plin_number,
        "payment_recipient_name": branch.payment_recipient_name,
        "maps_url": branch.maps_url,
        "yape_qr_configured": bool(branch.yape_qr_storage_path),
        "menu_card_configured": bool(branch.menu_card_storage_path),
        "agent_context_notes": branch.agent_context_notes,
        "active": branch.active,
    }


def staff_branch_view(data: dict, user: AuthContext) -> dict:
    if user.has_role("superadmin", "owner", "manager"):
        return data
    data.pop("agent_context_notes", None)
    if not user.has_role("cashier", "waiter", "branch_manager"):
        for field in ("yape_number", "plin_number", "payment_recipient_name"):
            data.pop(field, None)
    return data


def branch_for_user(db: Session, user: AuthContext, branch_id: int) -> Branch:
    branch = db.get(Branch, branch_id)
    if not branch:
        raise HTTPException(status_code=404, detail="Branch not found")
    ensure_branch_scope(user, branch.business_id, branch.id)
    if not user.is_superadmin:
        require_active_scope(db, branch.business_id, branch.id)
    return branch


def scoped_business_id(user: AuthContext, business_id: int | None) -> int:
    if business_id is not None:
        ensure_business_scope(user, business_id)
        return business_id
    if user.business_id is None:
        raise HTTPException(status_code=422, detail="business_id is required for superadmin requests")
    return user.business_id


def serialize_inventory(item: InventoryItem) -> dict:
    return {
        "id": item.id,
        "business_id": item.business_id,
        "branch_id": item.branch_id,
        "sku": item.sku,
        "name": item.name,
        "unit": item.unit,
        "quantity": float(item.quantity),
        "minimum_stock": float(item.minimum_stock),
        "unit_cost": float(item.unit_cost),
        "low_stock": item.quantity <= item.minimum_stock,
        "active": item.active,
        "version": item.version,
    }


def serialize_promotion(promotion: Promotion) -> dict:
    target_ids = [
        target.product_id if promotion.target_scope == "products" else target.category_id
        for target in promotion.targets
    ]
    return {
        "id": promotion.id,
        "business_id": promotion.business_id,
        "branch_id": promotion.branch_id,
        "name": promotion.name,
        "promotion_type": promotion.promotion_type,
        "discount_type": promotion.discount_type,
        "discount_value": float(promotion.discount_value) if promotion.discount_value is not None else None,
        "receive_quantity": promotion.receive_quantity,
        "pay_quantity": promotion.pay_quantity,
        "target_scope": promotion.target_scope,
        "target_ids": [target_id for target_id in target_ids if target_id is not None],
        "starts_on": promotion.starts_on,
        "ends_on": promotion.ends_on,
        "weekdays": promotion.weekdays or [],
        "service_channels": promotion.service_channels or [],
        "active": promotion.active,
        "sort_order": promotion.sort_order,
        "archived_at": promotion.archived_at,
        "version": promotion.version,
        "created_at": promotion.created_at,
        "updated_at": promotion.updated_at,
    }


def _validate_promotion_targets(
    db: Session,
    branch: Branch,
    target_scope: str,
    target_ids: list[int],
) -> None:
    model = Product if target_scope == "products" else Category
    found_ids = set(
        db.scalars(
            select(model.id).where(
                model.branch_id == branch.id,
                model.id.in_(target_ids),
            )
        )
    )
    if found_ids != set(target_ids):
        label = "productos" if target_scope == "products" else "categorías"
        raise HTTPException(status_code=422, detail=f"Hay {label} que no pertenecen a esta sucursal")


def _replace_promotion_targets(
    promotion: Promotion,
    target_scope: str,
    target_ids: list[int],
) -> None:
    promotion.targets.clear()
    for target_id in target_ids:
        promotion.targets.append(
            PromotionTarget(
                product_id=target_id if target_scope == "products" else None,
                category_id=target_id if target_scope == "categories" else None,
            )
        )


def serialize_catalog(
    db: Session,
    branch: Branch,
    *,
    available_only: bool = False,
    digital_only: bool = False,
) -> dict:
    category_query = (
        select(Category)
        .where(Category.branch_id == branch.id)
        .order_by(Category.sort_order, Category.name)
    )
    product_query = select(Product).where(Product.branch_id == branch.id)
    if available_only:
        category_query = category_query.where(Category.active.is_(True))
        active_category_ids = select(Category.id).where(
            Category.branch_id == branch.id,
            Category.active.is_(True),
        )
        product_query = product_query.where(
            Product.available.is_(True),
            or_(
                Product.category_id.is_(None),
                Product.category_id.in_(active_category_ids),
            ),
        )
    products = list(db.scalars(product_query.order_by(Product.sort_order, Product.name)))
    if digital_only:
        products = [
            product
            for product in products
            if any(channel.startswith("digital_") for channel in (product.service_channels or []))
        ]
    categories = list(db.scalars(category_query))
    product_ids = [product.id for product in products]

    variants = (
        list(
            db.scalars(
                select(ProductVariant)
                .where(ProductVariant.product_id.in_(product_ids))
                .order_by(ProductVariant.product_id, ProductVariant.id)
            )
        )
        if product_ids
        else []
    )
    links = (
        list(
            db.execute(
                select(ProductModifierGroup.product_id, ProductModifierGroup.group_id).where(
                    ProductModifierGroup.product_id.in_(product_ids)
                )
            )
        )
        if product_ids
        else []
    )
    groups = list(
        db.scalars(
            select(ModifierGroup)
            .where(
                ModifierGroup.business_id == branch.business_id,
                ModifierGroup.branch_id == branch.id,
            )
            .order_by(ModifierGroup.sort_order, ModifierGroup.name, ModifierGroup.id)
        )
    )
    group_ids = [group.id for group in groups]
    modifiers = (
        list(
            db.scalars(
                select(Modifier)
                .where(Modifier.group_id.in_(group_ids))
                .order_by(Modifier.group_id, Modifier.sort_order, Modifier.name, Modifier.id)
            )
        )
        if group_ids
        else []
    )
    recipe_items = (
        list(db.scalars(select(RecipeItem).where(RecipeItem.product_id.in_(product_ids))))
        if product_ids
        else []
    )
    inventory_ids = {component.inventory_item_id for component in recipe_items}
    inventory_by_id = (
        {
            item.id: item
            for item in db.scalars(
                select(InventoryItem).where(
                    InventoryItem.id.in_(inventory_ids),
                    InventoryItem.branch_id == branch.id,
                )
            )
        }
        if inventory_ids
        else {}
    )
    ingredients = list(
        db.scalars(
            select(InventoryItem)
            .where(InventoryItem.branch_id == branch.id)
            .order_by(InventoryItem.name, InventoryItem.id)
        )
    )
    combo_items = (
        list(
            db.scalars(
                select(ComboItem)
                .where(ComboItem.product_id.in_(product_ids))
                .order_by(ComboItem.product_id, ComboItem.sort_order, ComboItem.id)
            )
        )
        if product_ids
        else []
    )
    component_ids = {component.component_product_id for component in combo_items}
    component_by_id = (
        {
            product.id: product
            for product in db.scalars(
                select(Product).where(
                    Product.id.in_(component_ids),
                    Product.branch_id == branch.id,
                )
            )
        }
        if component_ids
        else {}
    )
    promotions = list(
        db.scalars(
            select(Promotion)
            .where(
                Promotion.branch_id == branch.id,
                Promotion.archived_at.is_(None),
            )
            .options(selectinload(Promotion.targets))
            .order_by(Promotion.sort_order, Promotion.name, Promotion.id)
        )
    )
    if available_only:
        promotions = [
            promotion
            for promotion in promotions
            if promotion_is_active(promotion)
            and any(channel.startswith("digital_") for channel in promotion.service_channels)
        ]

    group_payloads = {
        group.id: {
            "id": group.id,
            "branch_id": group.branch_id,
            "name": group.name,
            "internal_label": group.internal_label,
            "minimum": group.minimum,
            "maximum": group.maximum,
            "required": group.required,
            "allow_repeats": group.allow_repeats,
            "max_per_option": group.max_per_option,
            "sort_order": group.sort_order,
            "modifiers": [
                {
                    "id": modifier.id,
                    "name": modifier.name,
                    "price_delta": float(modifier.price_delta),
                    "active": modifier.active,
                    "available": modifier.available,
                    "sort_order": modifier.sort_order,
                }
                for modifier in modifiers
                if modifier.group_id == group.id and ((modifier.active and modifier.available) or not available_only)
            ],
        }
        for group in groups
    }

    unavailable_reasons = {
        product.id: selection_unavailable_reason(
            [variant for variant in variants if variant.product_id == product.id],
            [(group, [option for option in modifiers if option.group_id == group.id])
             for group in groups if any(link.product_id == product.id and link.group_id == group.id for link in links)],
        ) for product in products
    }
    return {
        "branch": serialize_branch(branch),
        "categories": [
            {
                "id": category.id,
                "name": category.name,
                "color": category.color,
                "sort_order": category.sort_order,
                "active": category.active,
            }
            for category in categories
        ],
        "modifier_groups": list(group_payloads.values()),
        "ingredients": [
            {
                "id": ingredient.id,
                "sku": ingredient.sku,
                "name": ingredient.name,
                "unit": ingredient.unit,
                "active": ingredient.active,
            }
            for ingredient in ingredients
            if ingredient.active or not available_only
        ],
        "products": [
            {
                "id": product.id,
                "category_id": product.category_id,
                "sku": product.sku,
                "name": product.name,
                "description": product.description,
                "price": float(product.price),
                "image_url": product_image_url(product),
                "service_channels": product.service_channels,
                "product_type": product.product_type,
                "available": product.available,
                "unavailable_reason": unavailable_reasons[product.id],
                "track_stock": product.track_stock,
                "preparation_station": product.preparation_station,
                "sort_order": product.sort_order,
                "variants": [
                    {
                        "id": variant.id,
                        "name": variant.name,
                        "price_delta": float(variant.price_delta),
                        "active": variant.active,
                        "available": variant.available,
                    }
                    for variant in variants
                    if variant.product_id == product.id and ((variant.active and variant.available) or not available_only)
                ],
                "modifier_groups": [
                    group_payloads[link.group_id]
                    for link in links
                    if link.product_id == product.id and link.group_id in group_payloads
                ],
                "recipe": [
                    {
                        "inventory_item_id": component.inventory_item_id,
                        "name": inventory_by_id[component.inventory_item_id].name,
                        "unit": inventory_by_id[component.inventory_item_id].unit,
                        "quantity": float(component.quantity),
                    }
                    for component in recipe_items
                    if component.product_id == product.id
                    and component.inventory_item_id in inventory_by_id
                ],
                "combo_components": [
                    {
                        "product_id": component.component_product_id,
                        "name": component_by_id[component.component_product_id].name,
                        "quantity": float(component.quantity),
                        "sort_order": component.sort_order,
                    }
                    for component in combo_items
                    if component.product_id == product.id
                    and component.component_product_id in component_by_id
                ],
            }
            for product in products
            if not available_only or unavailable_reasons[product.id] is None
        ],
        "promotions": [serialize_promotion(promotion) for promotion in promotions],
    }


TABLE_GRID_COLUMN_STEP = 128
TABLE_GRID_ROW_STEP = 104
TABLE_GRID_RIGHT_MARGIN = 100
TABLE_GRID_BOTTOM_MARGIN = 80


def table_fits_dimensions(columns: int, rows: int, position_x: int, position_y: int) -> bool:
    max_x = max(0, columns * TABLE_GRID_COLUMN_STEP - TABLE_GRID_RIGHT_MARGIN)
    max_y = max(0, rows * TABLE_GRID_ROW_STEP - TABLE_GRID_BOTTOM_MARGIN)
    return 0 <= position_x <= max_x and 0 <= position_y <= max_y


def table_fits_area(area: DiningArea, position_x: int, position_y: int) -> bool:
    return table_fits_dimensions(area.columns, area.rows, position_x, position_y)


def serialize_area(area: DiningArea) -> dict:
    return {
        "id": area.id,
        "branch_id": area.branch_id,
        "name": area.name,
        "sort_order": area.sort_order,
        "columns": area.columns,
        "rows": area.rows,
        "active": area.archived_at is None,
        "archived_at": area.archived_at,
        "version": area.version,
    }


def serialize_cash_register(db: Session, register: CashRegister) -> dict:
    has_open_session = db.scalar(
        select(CashSession.id).where(
            CashSession.register_id == register.id,
            CashSession.status == "open",
        ).limit(1)
    ) is not None
    return {
        "id": register.id,
        "branch_id": register.branch_id,
        "name": register.name,
        "active": register.active,
        "is_default": register.is_default,
        "has_open_session": has_open_session,
        "archived_at": register.archived_at,
        "version": register.version,
    }


def serialize_table(table: RestaurantTable) -> dict:
    return {
        "id": table.id,
        "business_id": table.business_id,
        "branch_id": table.branch_id,
        "area_id": table.area_id,
        "code": table.code,
        "name": table.name,
        "capacity": table.capacity,
        "position_x": table.position_x,
        "position_y": table.position_y,
        "width": table.width,
        "height": table.height,
        "shape": table.shape,
        "status": table.status,
        "version": table.version,
    }


def table_archive_snapshot(table: RestaurantTable) -> dict:
    return {**serialize_table(table), "active": table.archived_at is None, "archived_at": table.archived_at}


def serialize_reservation(db: Session, reservation: Reservation) -> dict:
    table_ids = list(
        db.scalars(
            select(ReservationTable.table_id).where(ReservationTable.reservation_id == reservation.id)
        )
    )
    return {
        "id": reservation.id,
        "business_id": reservation.business_id,
        "branch_id": reservation.branch_id,
        "customer_name": reservation.customer_name,
        "customer_phone": reservation.customer_phone,
        "party_size": reservation.party_size,
        "start_at": reservation.start_at,
        "end_at": reservation.end_at,
        "status": reservation.status,
        "source": reservation.source,
        "notes": reservation.notes,
        "table_ids": table_ids,
        "version": reservation.version,
    }


def kitchen_author_names(db: Session, business_id: int, branch_id: int, actors: set[str]) -> dict[str, str]:
    if not actors:
        return {}
    memberships = db.scalars(select(Membership).where(
        Membership.auth_user_id.in_(actors),
        Membership.business_id == business_id,
        or_(Membership.branch_id == branch_id, Membership.branch_id.is_(None)),
    ).order_by(Membership.branch_id.is_not(None), Membership.id)).all()
    names = {member.auth_user_id: member.full_name.strip() for member in memberships if member.full_name and member.full_name.strip()}
    staff = db.scalars(select(StaffMember).join(StaffMemberBranch, and_(
        StaffMemberBranch.staff_member_id == StaffMember.id,
        StaffMemberBranch.business_id == business_id,
        StaffMemberBranch.branch_id == branch_id,
    )).where(StaffMember.business_id == business_id, StaffMember.auth_user_id.in_(actors))).all()
    for member in staff:
        name = f"{member.first_name} {member.last_name or ''}".strip()
        if name:
            names[member.auth_user_id] = name
    return names


def ticket_utc(value: datetime | None) -> datetime | None:
    # SQLite drops tzinfo on read; these persisted instants are always UTC.
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


def serialize_ticket(
    ticket: KitchenTicket,
    *,
    order: Order | None = None,
    table_name: str | None = None,
    created_by_name: str | None = None,
) -> dict:
    context = {key: value for key, value in effective_ticket_context(ticket).items()
               if key != "_pos_printing"}
    return {
        "id": ticket.id,
        "business_id": ticket.business_id,
        "branch_id": ticket.branch_id,
        "order_id": ticket.order_id,
        "order_number": context.get("order_number") or (order.number if order else None),
        "order_folio": order.folio if order is not None else context.get("order_folio"),
        "channel": context.get("channel") or (order.channel if order else None),
        "source": context.get("source") or (order.source if order else None),
        "customer_name": context.get("customer_name") or (order.customer_name if order else None),
        "table_id": context.get("table_id") or (order.table_id if order else None),
        "table_name": context.get("table_name") or table_name,
        "created_by": context.get("created_by") or (order.created_by if order else None),
        "created_by_name": context["created_by_name"] if "created_by_name" in context else created_by_name,
        "station": ticket.station,
        "kind": ticket.kind,
        "context": context,
        "status": ticket.status,
        "sequence": ticket.sequence,
        "version": ticket.version,
        "items": effective_ticket_items(ticket),
        "fired_at": ticket_utc(ticket.fired_at),
        "created_at": ticket_utc(ticket.fired_at),
        "started_at": ticket_utc(ticket.started_at),
        "ready_at": ticket_utc(ticket.ready_at),
        "print_count": ticket.print_count,
    }


ORDER_REVIEW_EVIDENCE_STATUSES = {"evidence_received", "under_review"}


def serialize_pos_order(order: Order) -> dict:
    return {**serialize_order(order), "checkout_register_id": order.checkout_register_id}


def kitchen_action_response(user: AuthContext, result: dict) -> dict:
    if user.has_role("owner", "manager", "superadmin"):
        return result
    order = result["order"]
    fields = ("id", "folio", "channel", "status", "table_id", "version")
    return {**result, "order": {field: order.get(field) for field in fields}}


def serialize_order_summary(
    order: Order, *, requires_review: bool, paid_amount: Decimal = Decimal("0"), refunded_amount: Decimal = Decimal("0")
) -> dict:
    return {
        "id": order.id,
        "number": order.number,
        "folio": order.folio,
        "customer_name": order.customer_name,
        "customer_phone": order.customer_phone,
        "channel": order.channel,
        "source": order.source,
        "created_at": order.created_at,
        "payment_status": order.payment_status,
        "status": order.status,
        "total": float(order.total or 0),
        "delivery_fee": float(order.delivery_fee or 0),
        "requires_review": requires_review,
        "delivery_fee_status": order.delivery_fee_status,
        "final_total": None if order.delivery_fee_status == "pending_quote" else float(order.total or 0),
        "paid_amount": float(money(paid_amount)),
        "financial_summary": financial_summary(order, paid_amount, refunded_amount),
        "item_count": len(active_order_items(order)),
        "checkout_register_id": order.checkout_register_id,
        "version": order.version,
        "recent_modification": getattr(order, "_recent_modification", None),
        "recent_agent_addition": getattr(order, "_recent_agent_addition", None),
    }


def serialize_payment(payment: Payment, *, cash_register_name: str | None = None) -> dict:
    return {
        "id": payment.id,
        "order_id": payment.order_id,
        "cash_session_id": payment.cash_session_id,
        "cash_register_name": cash_register_name,
        "method": payment.method,
        "status": payment.status,
        "amount": float(payment.amount),
        "external_reference": payment.external_reference,
        "note": payment.note,
        "received_at": payment.received_at,
        "created_by": payment.created_by,
    }


@api.get("/health", tags=["system"])
def health(db: Session = Depends(get_db)):
    db.execute(select(1))
    import os
    return {"status": "ok", "service": "impulsa-pos-api", "version": "1.1.1",
        "api_contract_version": "1.1.1", "build_revision": os.getenv("RENDER_GIT_COMMIT"),
        "capabilities": ["typed_agent_context", "selection_requirements", "validate_selection", "turn_context", "durable_conversations", "native_queue_readiness"]}


@api.get("/me", tags=["auth"])
def me(user: AuthContext = Depends(get_current_user)):
    return {
        "user_id": user.user_id,
        "email": user.email,
        "role": user.role,
        "roles": list(user.roles or (() if user.role == "staff" else (user.role,))),
        "branch_ids": user.branch_ids,
        "cash_register_ids": user.cash_register_ids,
        "business_id": user.business_id,
        "branch_id": user.branch_id,
    }


@api.get("/admin/businesses", tags=["superadmin"])
def list_businesses(
    user: AuthContext = Depends(require_roles("superadmin")),
    db: Session = Depends(get_db),
):
    businesses = list(db.scalars(select(Business).order_by(Business.created_at.desc())))
    return [serialize_business(db, business) for business in businesses]


@api.post("/admin/businesses", status_code=201, tags=["superadmin"])
def create_business_endpoint(
    payload: BusinessCreate,
    user: AuthContext = Depends(require_roles("superadmin")),
    db: Session = Depends(get_db),
):
    business = Business(name=payload.name, slug=payload.slug, plan=POS_PLAN)
    db.add(business)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Business slug already exists") from exc
    for module in MODULES:
        db.add(ModuleEntitlement(business_id=business.id, module=module, enabled=True))
    audit(db, user, "business.created", "business", business.id, business.id)
    db.commit()
    return serialize_business(db, business)


@api.patch("/admin/businesses/{business_id}", tags=["superadmin"])
def update_business_endpoint(
    business_id: int,
    payload: BusinessUpdate,
    user: AuthContext = Depends(require_roles("superadmin")),
    db: Session = Depends(get_db),
):
    business = db.get(Business, business_id)
    if not business:
        raise HTTPException(status_code=404, detail="Business not found")
    values = payload.model_dump(exclude_unset=True, exclude={"modules"})
    for key, value in values.items():
        setattr(business, key, value)
    if payload.modules is not None:
        existing = {
            item.module: item
            for item in db.scalars(
                select(ModuleEntitlement).where(ModuleEntitlement.business_id == business.id)
            )
        }
        for module, enabled in payload.modules.items():
            if module not in MODULES:
                continue
            if module in existing:
                existing[module].enabled = enabled
            else:
                db.add(ModuleEntitlement(business_id=business.id, module=module, enabled=enabled))
    audit(db, user, "business.updated", "business", business.id, business.id, values)
    db.commit()
    return serialize_business(db, business)


@api.get("/admin/metrics", tags=["superadmin"])
def admin_metrics(
    user: AuthContext = Depends(require_roles("superadmin")),
    db: Session = Depends(get_db),
):
    today = datetime.combine(date.today(), time.min, tzinfo=timezone.utc)
    return {
        "businesses": db.scalar(select(func.count(Business.id))) or 0,
        "active_businesses": db.scalar(select(func.count(Business.id)).where(Business.status == "active")) or 0,
        "branches": db.scalar(select(func.count(Branch.id))) or 0,
        "orders_today": db.scalar(select(func.count(Order.id)).where(Order.created_at >= today)) or 0,
        "sales_today": float(
            db.scalar(
                select(func.coalesce(func.sum(Order.total), 0)).where(
                    Order.created_at >= today,
                    Order.status == "closed",
                )
            )
            or 0
        ),
    }


@api.get("/admin/audit", tags=["superadmin"])
def admin_audit(
    limit: int = Query(default=100, ge=1, le=500),
    user: AuthContext = Depends(require_roles("superadmin")),
    db: Session = Depends(get_db),
):
    events = list(db.scalars(select(AuditEvent).order_by(AuditEvent.created_at.desc()).limit(limit)))
    return [
        {
            "id": event.id,
            "business_id": event.business_id,
            "actor_id": event.actor_id,
            "action": event.action,
            "entity_type": event.entity_type,
            "entity_id": event.entity_id,
            "payload": event.payload,
            "created_at": event.created_at,
        }
        for event in events
    ]


@api.get("/admin/businesses/{business_id}/overview", tags=["superadmin"])
def business_overview(
    business_id: int,
    user: AuthContext = Depends(require_roles("superadmin")),
    db: Session = Depends(get_db),
):
    business = db.get(Business, business_id)
    if not business:
        raise HTTPException(status_code=404, detail="Business not found")
    last_activity = db.scalar(select(func.max(AuditEvent.created_at)).where(AuditEvent.business_id == business.id))
    return {
        "business": serialize_business(db, business),
        "branches": db.scalar(select(func.count(Branch.id)).where(Branch.business_id == business.id)) or 0,
        "users": db.scalar(
            select(func.count(Membership.id)).where(
                Membership.business_id == business.id,
                Membership.active.is_(True),
            )
        ) or 0,
        "orders": db.scalar(select(func.count(Order.id)).where(Order.business_id == business.id)) or 0,
        "sales": float(
            db.scalar(
                select(func.coalesce(func.sum(Order.total), 0)).where(
                    Order.business_id == business.id,
                    Order.status == "closed",
                )
            ) or 0
        ),
        "pending_invitations": db.scalar(
            select(func.count(Invitation.id)).where(
                Invitation.business_id == business.id,
                Invitation.status == "pending",
            )
        ) or 0,
        "last_activity": last_activity,
    }


@api.get("/admin/invitations", tags=["superadmin"])
def list_invitations(
    business_id: int | None = None,
    user: AuthContext = Depends(require_roles("superadmin")),
    db: Session = Depends(get_db),
):
    statement = select(Invitation).order_by(Invitation.created_at.desc()).limit(300)
    if business_id is not None:
        statement = statement.where(Invitation.business_id == business_id)
    return [serialize_invitation(item) for item in db.scalars(statement)]


@api.get("/admin/businesses/{business_id}/memberships", tags=["superadmin"])
def list_business_memberships(
    business_id: int,
    user: AuthContext = Depends(require_roles("superadmin")),
    db: Session = Depends(get_db),
):
    if not db.get(Business, business_id):
        raise HTTPException(status_code=404, detail="Business not found")
    memberships = db.scalars(
        select(Membership)
        .where(Membership.business_id == business_id)
        .order_by(Membership.active.desc(), Membership.full_name, Membership.email)
    )
    return [
        {
            "id": item.id,
            "email": item.email,
            "full_name": item.full_name,
            "business_id": item.business_id,
            "branch_id": item.branch_id,
            "role": item.role,
            "active": item.active,
            "created_at": item.created_at,
            "updated_at": item.updated_at,
            **reset_capabilities(db, item),
        }
        for item in memberships
    ]


@api.patch("/admin/memberships/{membership_id}", tags=["superadmin"])
def update_business_membership(
    membership_id: int,
    payload: MembershipUpdate,
    user: AuthContext = Depends(require_roles("superadmin")),
    db: Session = Depends(get_db),
):
    membership = db.get(Membership, membership_id)
    if not membership or membership.business_id is None:
        raise HTTPException(status_code=404, detail="Membership not found")
    values = payload.model_dump(exclude_unset=True)
    for key, value in values.items():
        setattr(membership, key, value)
    audit(
        db,
        user,
        "membership.updated",
        "membership",
        membership.id,
        membership.business_id,
        values,
    )
    db.commit()
    return {
        "id": membership.id,
        "email": membership.email,
        "full_name": membership.full_name,
        "business_id": membership.business_id,
        "branch_id": membership.branch_id,
        "role": membership.role,
        "active": membership.active,
        "updated_at": membership.updated_at,
    }


@api.post("/admin/invitations", status_code=201, tags=["superadmin"])
async def create_invitation(
    payload: InvitationCreate,
    user: AuthContext = Depends(require_roles("superadmin")),
    db: Session = Depends(get_db),
):
    business = db.get(Business, payload.business_id)
    if not business:
        raise HTTPException(status_code=404, detail="Business not found")
    requires_branch = payload.role in {"cashier", "waiter", "dispatcher"}
    if requires_branch and payload.branch_id is None:
        raise HTTPException(status_code=422, detail="Selecciona una sucursal activa para invitar a este miembro.")
    if payload.branch_id is not None:
        branch = db.get(Branch, payload.branch_id, with_for_update={"read": True})
        if not branch or branch.business_id != business.id:
            raise HTTPException(status_code=422, detail="Branch does not belong to business")
        if requires_branch and (not branch.active or branch.archived_at is not None):
            raise HTTPException(status_code=422, detail="La sucursal de la invitación debe estar activa.")
    invitation, raw_token = create_invitation_record(
        db,
        user,
        business,
        payload.email,
        payload.role,
        payload.branch_id,
    )
    db.commit()
    return await deliver_invitation(invitation, raw_token)


@api.post("/invitations/accept", tags=["auth"])
def accept_invitation(
    payload: InvitationAccept,
    user: AuthContext = Depends(get_authenticated_identity),
    db: Session = Depends(get_db),
):
    token_hash = hashlib.sha256(payload.token.encode()).hexdigest()
    from .settings_service import lock_staff_business, staff_roles
    from .models import StaffEmailConfirmation

    business_id = db.scalar(select(Invitation.business_id).where(Invitation.token_hash == token_hash))
    if business_id is None:
        raise HTTPException(status_code=404, detail="Invitation is invalid or already used")
    lock_staff_business(db, business_id)
    invitation = db.scalar(
        select(Invitation).where(
            Invitation.token_hash == token_hash,
            Invitation.status == "pending",
        ).with_for_update()
    )
    if not invitation:
        raise HTTPException(status_code=404, detail="Invitation is invalid or already used")
    expires_at = invitation.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at < utcnow():
        invitation.status = "expired"
        db.commit()
        raise HTTPException(status_code=410, detail="Invitation has expired")
    if not user.email or user.email.lower() != invitation.email:
        raise HTTPException(status_code=403, detail="Invitation belongs to another email address")
    staff_member = db.scalar(
        select(StaffMember).where(
            StaffMember.business_id == invitation.business_id,
            StaffMember.email == invitation.email,
        )
    )
    if staff_member:
        if (not staff_member.active or staff_member.archived_at or not staff_member.email_access
                or staff_member.auth_user_id not in (None, user.user_id)
                or db.get(StaffEmailConfirmation, staff_member.id)):
            raise HTTPException(409, "Esta invitación ya no está vigente.")
        roles = staff_roles(db, staff_member.id)
        invitation.role = roles[0] if roles else "staff"
        invitation.branch_id = None
    membership = db.scalar(
        select(Membership).where(
            Membership.auth_user_id == user.user_id,
            Membership.business_id == invitation.business_id,
            Membership.branch_id == invitation.branch_id,
        )
    )
    if not membership:
        membership = Membership(
            auth_user_id=user.user_id,
            email=invitation.email,
            full_name=invitation.email.split("@", 1)[0],
            business_id=invitation.business_id,
            branch_id=invitation.branch_id,
            role=invitation.role,
            active=True,
        )
        db.add(membership)
    else:
        membership.role = invitation.role
        membership.active = True
    if staff_member:
        staff_member.auth_user_id = user.user_id
        staff_member.version += 1
    invitation.status = "accepted"
    invitation.accepted_at = utcnow()
    audit(db, user, "invitation.accepted", "invitation", invitation.id, invitation.business_id)
    db.commit()
    return {
        "status": "accepted",
        "business_id": invitation.business_id,
        "branch_id": invitation.branch_id,
        "role": invitation.role,
    }


@api.get("/context", tags=["restaurant"])
def restaurant_context(
    business_id: int | None = None,
    user: AuthContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    resolved = scoped_business_id(user, business_id)
    business = db.get(Business, resolved)
    if not business:
        raise HTTPException(status_code=404, detail="Business not found")
    branch_statement = select(Branch).where(Branch.business_id == resolved)
    if not user.is_superadmin:
        branch_statement = branch_statement.where(Branch.active.is_(True), Branch.archived_at.is_(None))
    if not user.is_superadmin and user.branch_id is not None:
        branch_statement = branch_statement.where(Branch.id == user.branch_id)
    elif user.branch_ids is not None:
        branch_statement = branch_statement.where(Branch.id.in_(user.branch_ids))
    elif not user.is_superadmin:
        staff_member = db.scalar(
            select(StaffMember).where(
                StaffMember.business_id == resolved,
                StaffMember.auth_user_id == user.user_id,
                StaffMember.active.is_(True),
            )
        )
        if staff_member:
            allowed_branch_ids = list(
                db.scalars(
                    select(StaffMemberBranch.branch_id).where(
                        StaffMemberBranch.staff_member_id == staff_member.id
                    )
                )
            )
            branch_statement = branch_statement.where(Branch.id.in_(allowed_branch_ids or [-1]))
    branches = list(db.scalars(branch_statement.order_by(Branch.name)))
    available = {item.id for item in branches if item.active and item.archived_at is None}
    preferred = db.get(BranchPreference, (user.user_id, resolved)) if available and not user.device_id else None
    initial_branch_id = preferred.branch_id if preferred and preferred.branch_id in available else min(available, default=None)
    fiscal_access = {}
    if ((user.device_id and user.staff_member_id or user.verified_account_session)
            and (os.getenv("FISCAL_LOCAL_ENABLED", "").lower() == "true"
                 or os.getenv("FISCAL_PILOT_ENABLED", "").lower() == "true"
                 or os.getenv("FISCAL_COMMERCIAL_ENABLED", "").lower() == "true")):
        from .fiscal.config import FiscalSettings
        from .fiscal.sales_access import can_manage_fiscal, sales_branches
        # A fiscal configuration fault must never prevent access to the main POS.
        try:
            fiscal_settings = FiscalSettings.from_env()
        except ValueError:
            fiscal_settings = FiscalSettings()
        if fiscal_settings.enabled:
            branch_id = user.branch_id
            if fiscal_settings.commercial and not branch_id and branches:
                branch_id = branches[0].id
            if fiscal_settings.production_scope:
                branch_id = branch_id or fiscal_settings.production_scope[1]
                if not any(branch.id == branch_id for branch in branches):
                    branch_id = None
            scoped_user = replace(user, business_id=resolved, branch_id=branch_id)
            pilot = fiscal_settings.allows_scope(scoped_user.business_id, branch_id)
            if branch_id and (not fiscal_settings.production_scope or pilot):
                from sqlalchemy.exc import DBAPIError
                try:
                    with db.begin_nested():
                        candidates = [branch.id for branch in branches] if fiscal_settings.commercial else [branch_id]
                        sales = sales_branches(db, scoped_user, candidates, hosted=pilot)
                    if fiscal_settings.commercial:
                        fiscal_access.update(fiscal_commercial_enabled=True, fiscal_branch_id=branch_id,
                                             fiscal_sales_branch_ids=sales)
                    if sales:
                        fiscal_access["fiscal_sales_enabled"] = True
                    if can_manage_fiscal(scoped_user):
                        fiscal_access["fiscal_management_enabled"] = True
                    if pilot and "owner" in {scoped_user.role, *scoped_user.roles}:
                        fiscal_access["fiscal_link_enabled"] = True
                    if fiscal_settings.production_scope and pilot and sales:
                        fiscal_access.update(fiscal_pilot_enabled=True, fiscal_pilot_branch_id=branch_id)
                except DBAPIError:
                    # POS access remains usable during a fiscal schema or grant rollout.
                    pass
    return {
        "business": serialize_business(db, business),
        "branches": [staff_branch_view(serialize_branch(item), user) for item in branches],
        "preferred_branch_id": initial_branch_id,
        "role": user.role,
        "roles": sorted(effective_roles(db, user, resolved)),
        **fiscal_access,
        "branch_ids": user.branch_ids,
        "cash_register_ids": user.cash_register_ids,
    }


@api.put("/context/preferred-branch/{branch_id}", status_code=204, tags=["restaurant"])
def remember_branch(branch_id: int, user: AuthContext = Depends(get_current_user), db: Session = Depends(get_db)):
    if user.device_id:
        raise HTTPException(403, "El acceso por PIN está vinculado a la sucursal del terminal.")
    business_id = scoped_business_id(user, None)
    ensure_branch_scope(user, business_id, branch_id)
    require_active_scope(db, business_id, branch_id)
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    statement = insert(BranchPreference).values(auth_user_id=user.user_id, business_id=business_id, branch_id=branch_id)
    db.execute(statement.on_conflict_do_update(
        index_elements=["auth_user_id", "business_id"], set_={"branch_id": branch_id},
    ))
    db.commit()
    return Response(status_code=204)


@api.get("/branches", tags=["branches"])
def list_branches(
    business_id: int | None = None,
    user: AuthContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    resolved = scoped_business_id(user, business_id)
    statement = select(Branch).where(Branch.business_id == resolved)
    if not user.is_superadmin and user.branch_id is not None:
        statement = statement.where(Branch.id == user.branch_id)
    elif user.branch_ids is not None:
        statement = statement.where(Branch.id.in_(user.branch_ids))
    elif not user.is_superadmin:
        staff_member = db.scalar(
            select(StaffMember).where(
                StaffMember.business_id == resolved,
                StaffMember.auth_user_id == user.user_id,
                StaffMember.active.is_(True),
            )
        )
        if staff_member:
            allowed_branch_ids = list(
                db.scalars(
                    select(StaffMemberBranch.branch_id).where(
                        StaffMemberBranch.staff_member_id == staff_member.id
                    )
                )
            )
            statement = statement.where(Branch.id.in_(allowed_branch_ids or [-1]))
    return [staff_branch_view(serialize_branch(item), user) for item in db.scalars(statement.order_by(Branch.name))]


@api.post("/branches", status_code=201, tags=["branches"])
def create_branch_endpoint(
    business_id: int,
    payload: AdditionalBranchCreate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager")),
    db: Session = Depends(get_db),
):
    ensure_business_scope(user, business_id)
    source = None
    copy_key = None
    if payload.copy_menu_from_branch_id is not None:
        source = catalog_source(db, user, business_id, payload.copy_menu_from_branch_id)
        lock_branches(db, source.id)
        copy_key = issuance_fingerprint(payload)
        previous = get_idempotent_response(db, "branch.create.with-menu", copy_key, business_id)
        if previous:
            return serialize_branch(branch_for_user(db, user, previous["branch_id"]))
        if db.scalar(select(Branch.id).where(Branch.business_id == business_id, Branch.slug == payload.slug)):
            raise HTTPException(409, "Ya existe una sucursal con ese slug.")
    branch = Branch(business_id=business_id, **payload.model_dump(exclude={"copy_menu_from_branch_id"}))
    db.add(branch)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        if db.scalar(select(Branch.id).where(Branch.business_id == business_id, Branch.slug == payload.slug)):
            raise HTTPException(409, "Ya existe una sucursal con ese slug.")
        raise
    get_or_create_branch_settings(db, branch)
    get_or_create_primary_schedule(db, branch)
    db.add(DiningArea(business_id=business_id, branch_id=branch.id, name="Salón principal"))
    db.add(
        CashRegister(
            business_id=business_id,
            branch_id=branch.id,
            name="Caja principal",
            is_default=True,
        )
    )
    audit(db, user, "branch.created", "branch", branch.id, business_id)
    with independent_photos(db) as copy_photo:
        if source:
            db.flush()
            plan = CatalogCopy(db, source, branch, lock=True)
            plan.apply(db, copy_photo)
            audit(db, user, "branch.menu_copied", "branch", branch.id, business_id,
                  {"source_branch_id": source.id}, branch_id=branch.id)
            save_idempotent_response(db, "branch.create.with-menu", copy_key, business_id, {"branch_id": branch.id})
        db.commit()
    return serialize_branch(branch)


def catalog_source(db, user, business_id, source_id):
    source = branch_for_user(db, user, source_id)
    if source.business_id != business_id or not source.active or source.archived_at is not None:
        raise HTTPException(422, "Elige una sucursal de origen activa del mismo negocio.")
    return source


def menu_copy_branches(db, user, target_id, source_id):
    target = branch_for_user(db, user, target_id)
    if not target.active or target.archived_at is not None or target_id == source_id:
        raise HTTPException(422, "Elige dos sucursales activas distintas.")
    source = catalog_source(db, user, target.business_id, source_id)
    return source, target


@api.get("/branches/{branch_id}/menu-copy", tags=["branches"])
def preview_branch_menu_copy(
    branch_id: int, source_branch_id: int,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager")),
    db: Session = Depends(get_db),
):
    source, target = menu_copy_branches(db, user, branch_id, source_branch_id)
    return CatalogCopy(db, source, target).preview()


@api.post("/branches/{branch_id}/menu-copy", tags=["branches"])
def apply_branch_menu_copy(
    branch_id: int, payload: BranchMenuCopy,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager")),
    db: Session = Depends(get_db),
):
    source, target = menu_copy_branches(db, user, branch_id, payload.source_branch_id)
    lock_branches(db, source.id, target.id)
    scope = f"branch.menu-copy:{source.id}:{target.id}"
    previous = get_idempotent_response(db, scope, payload.preview_revision, target.business_id)
    if previous:
        return previous
    plan = CatalogCopy(db, source, target, lock=True)
    if plan.revision != payload.preview_revision:
        raise HTTPException(409, "El catálogo cambió. Vuelve a revisar la vista previa.")
    with independent_photos(db) as copy_photo:
        plan.apply(db, copy_photo)
        result = {"added": {key: len(rows) for key, rows in plan.preview()["add"].items()}}
        audit(db, user, "branch.menu_copied", "branch", target.id, target.business_id,
              {"source_branch_id": source.id, **result}, branch_id=target.id)
        save_idempotent_response(db, scope, plan.revision, target.business_id, result)
        db.commit()
    return result


@api.patch("/branches/{branch_id}", tags=["branches"])
def update_branch_endpoint(
    branch_id: int,
    payload: BranchUpdate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "branch_manager")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, branch_id)
    if {"active", "agent_context_notes"}.intersection(payload.model_fields_set) and not user.has_role("superadmin", "owner", "manager"):
        raise HTTPException(403, "Este cambio requiere un administrador.")
    values = payload.model_dump(exclude_unset=True)
    for key, value in values.items():
        setattr(branch, key, value)
    audit(db, user, "branch.updated", "branch", branch.id, branch.business_id, values)
    db.commit()
    return serialize_branch(branch)


def serialize_integration_credential(credential: IntegrationCredential) -> dict:
    return {
        "id": credential.id,
        "business_id": credential.business_id,
        "branch_id": credential.branch_id,
        "name": credential.name,
        "token_prefix": credential.token_prefix,
        "scopes": credential.scopes,
        "profile": credential.profile,
        "active": credential.active,
        "last_used_at": credential.last_used_at,
        "expires_at": credential.expires_at,
        "revoked_at": credential.revoked_at,
        "created_at": credential.created_at,
        "updated_at": credential.updated_at,
    }


def issue_integration_token() -> tuple[str, str, str]:
    token_id = secrets.token_urlsafe(9).replace("-", "").replace("_", "")[:12]
    prefix = f"esc_live_{token_id}"
    token = f"{prefix}.{secrets.token_urlsafe(32)}"
    return token, prefix, hash_integration_token(token)


def supabase_admin_headers() -> dict[str, str]:
    settings = get_settings()
    if not settings.supabase_url or not settings.supabase_service_role_key:
        raise HTTPException(
            status_code=503,
            detail="Supabase Auth no está configurado para crear el acceso del restaurante",
        )
    return {
        "apikey": settings.supabase_service_role_key,
        "Authorization": f"Bearer {settings.supabase_service_role_key}",
        "Content-Type": "application/json",
    }


def supabase_owner_function_url() -> str:
    settings = get_settings()
    if not settings.supabase_url:
        raise HTTPException(
            status_code=503,
            detail="Supabase Auth no está configurado para crear el acceso del restaurante",
        )
    function_name = settings.supabase_owner_provision_function.strip()
    if not function_name:
        raise HTTPException(
            status_code=503,
            detail="La función segura para crear propietarios no está configurada",
        )
    return f"{settings.supabase_url.rstrip('/')}/functions/v1/{function_name}"


def caller_bearer_headers(caller_authorization: str | None) -> dict[str, str]:
    if not caller_authorization or not caller_authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=503,
            detail="La sesión del superadmin es necesaria para crear el acceso del restaurante",
        )
    return {
        "Authorization": caller_authorization,
        "Content-Type": "application/json",
    }


async def create_supabase_owner_account(
    email: str,
    password: str,
    full_name: str,
    business_id: int,
    caller_authorization: str | None = None,
) -> str:
    settings = get_settings()
    use_admin_api = bool(settings.supabase_service_role_key)
    if use_admin_api:
        url = f"{settings.supabase_url.rstrip('/')}/auth/v1/admin/users"
        headers = supabase_admin_headers()
        body = {
            "email": email,
            "password": password,
            "email_confirm": True,
            "user_metadata": {"full_name": full_name},
            "app_metadata": {
                "provisioned_by": "escalar_admin",
                "business_id": business_id,
            },
        }
    else:
        url = supabase_owner_function_url()
        headers = caller_bearer_headers(caller_authorization)
        body = {
            "action": "create",
            "email": email,
            "password": password,
            "full_name": full_name,
            "business_id": business_id,
        }
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                url,
                headers=headers,
                json=body,
            )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502,
            detail="Supabase Auth no respondió al crear el usuario del restaurante",
        ) from exc

    if not response.is_success:
        error_text = response.text.lower()
        if response.status_code in {401, 403}:
            raise HTTPException(
                status_code=response.status_code,
                detail="La sesión del superadmin no autorizó la creación del usuario",
            )
        if response.status_code in {400, 409, 422} and any(
            marker in error_text for marker in ("already", "registered", "exists")
        ):
            raise HTTPException(
                status_code=409,
                detail="Ese usuario ya existe en Supabase Auth. Usa otro correo o gestiona su acceso existente.",
            )
        raise HTTPException(
            status_code=502,
            detail="Supabase Auth rechazó la creación del usuario del restaurante",
        )

    result = response.json()
    user_id = result.get("id") or (result.get("user") or {}).get("id")
    if not user_id:
        raise HTTPException(
            status_code=502,
            detail="Supabase Auth creó una respuesta sin identificador de usuario",
        )
    return str(user_id)


async def delete_supabase_auth_user(
    user_id: str,
    caller_authorization: str | None = None,
) -> None:
    """Best-effort compensation when the POS transaction cannot be committed."""
    settings = get_settings()
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            if settings.supabase_service_role_key:
                await client.delete(
                    f"{settings.supabase_url.rstrip('/')}/auth/v1/admin/users/{user_id}",
                    headers=supabase_admin_headers(),
                )
            else:
                await client.post(
                    supabase_owner_function_url(),
                    headers=caller_bearer_headers(caller_authorization),
                    json={"action": "delete", "user_id": user_id},
                )
    except (HTTPException, httpx.HTTPError):
        # The original onboarding error remains authoritative. Operators can
        # reconcile this exceptional case from Supabase's audit trail.
        return


@api.post("/admin/onboarding/restaurants", status_code=201, tags=["superadmin"])
async def onboard_restaurant(
    payload: RestaurantOnboardingCreate,
    request: Request,
    response: Response,
    user: AuthContext = Depends(require_roles("superadmin")),
    db: Session = Depends(get_db),
):
    if db.scalar(select(Business.id).where(Business.slug == payload.business.slug)):
        raise HTTPException(status_code=409, detail="Business slug already exists")

    business = Business(
        name=payload.business.name,
        slug=payload.business.slug,
        plan=POS_PLAN,
    )
    db.add(business)
    supabase_user_id: str | None = None
    notifications_credential: IntegrationCredential | None = None
    notifications_token: str | None = None
    caller_authorization = request.headers.get("Authorization")
    try:
        # A concurrent slug insert may wait for this transaction. Keep that wait
        # off the event loop so the first request can finish its Auth call.
        await run_in_threadpool(db.flush)
        for module in MODULES:
            db.add(
                ModuleEntitlement(
                    business_id=business.id,
                    module=module,
                    enabled=True,
                )
            )

        branch = Branch(business_id=business.id, **payload.branch.model_dump())
        db.add(branch)
        db.flush()
        get_or_create_branch_settings(db, branch)
        get_or_create_primary_schedule(db, branch)
        db.add(DiningArea(business_id=business.id, branch_id=branch.id, name="Salón principal"))
        db.add(
            CashRegister(
                business_id=business.id,
                branch_id=branch.id,
                name="Caja principal",
                is_default=True,
            )
        )

        integration_token, prefix, token_hash = issue_integration_token()
        credential = IntegrationCredential(
            business_id=business.id,
            branch_id=branch.id,
            name=payload.credential_name,
            profile=payload.integration_profile,
            token_prefix=prefix,
            token_hash=token_hash,
            scopes=payload.integration_scopes,
            created_by=user.user_id,
        )
        db.add(credential)
        db.flush()
        if payload.create_pos_notifications:
            notifications_token, notifications_prefix, notifications_hash = issue_integration_token()
            notifications_credential = IntegrationCredential(
                business_id=business.id,
                branch_id=branch.id,
                name=f"Avisos POS - {branch.name}"[:120],
                profile="generic",
                token_prefix=notifications_prefix,
                token_hash=notifications_hash,
                scopes=["events:deliver", "events:read", "menu:read", "orders:read"],
                created_by=user.user_id,
            )
            db.add(notifications_credential)
            db.flush()

        owner_email = payload.owner_email.strip().lower()
        owner_name = payload.owner_name.strip()
        supabase_user_id = await create_supabase_owner_account(
            owner_email,
            payload.owner_password.get_secret_value(),
            owner_name,
            business.id,
            caller_authorization,
        )
        membership = Membership(
            auth_user_id=supabase_user_id,
            email=owner_email,
            full_name=owner_name,
            business_id=business.id,
            branch_id=None,
            role="owner",
            active=True,
        )
        db.add(membership)
        db.flush()

        audit(db, user, "business.created", "business", business.id, business.id)
        audit(db, user, "branch.created", "branch", branch.id, business.id)
        audit(
            db,
            user,
            "integration_credential.created",
            "integration_credential",
            credential.id,
            business.id,
            {"branch_id": branch.id, "scopes": payload.integration_scopes},
        )
        if notifications_credential is not None:
            audit(
                db, user, "integration_credential.created", "integration_credential",
                notifications_credential.id, business.id,
                {"branch_id": branch.id, "scopes": notifications_credential.scopes},
            )
        audit(
            db,
            user,
            "restaurant.onboarded",
            "business",
            business.id,
            business.id,
            {
                "branch_id": branch.id,
                "owner_email": owner_email,
                "owner_user_id": supabase_user_id,
            },
        )
        settings = get_settings()
        api_base_url = (settings.public_api_base_url or f"{str(request.base_url).rstrip('/')}/api/v1").rstrip("/")
        agent_package = integration_package(api_base_url, business.id, branch.id, credential.scopes, credential.profile)
        notifications_package = (
            integration_package(api_base_url, business.id, branch.id,
                                notifications_credential.scopes, notifications_credential.profile)
            if notifications_credential is not None else None
        )
        db.commit()
    except HTTPException:
        db.rollback()
        if supabase_user_id:
            await delete_supabase_auth_user(supabase_user_id, caller_authorization)
        raise
    except IntegrityError as exc:
        db.rollback()
        if supabase_user_id:
            await delete_supabase_auth_user(supabase_user_id, caller_authorization)
        raise HTTPException(status_code=409, detail="Restaurant onboarding conflicts with existing data") from exc
    except Exception as exc:
        db.rollback()
        if supabase_user_id:
            await delete_supabase_auth_user(supabase_user_id, caller_authorization)
        raise HTTPException(status_code=500, detail="No se pudo completar el alta del restaurante") from exc

    integration_base = f"{api_base_url}/integrations"
    response.headers["Cache-Control"] = "no-store"
    return {
        "integration": agent_package,
        **({"pos_notifications": {
            "credential": {**serialize_integration_credential(notifications_credential), "token": notifications_token},
            "integration": notifications_package,
        }} if notifications_credential is not None else {}),
        "business": serialize_business(db, business),
        "branch": serialize_branch(branch),
        "owner_access": {
            "user_id": supabase_user_id,
            "email": owner_email,
            "full_name": owner_name,
            "role": "owner",
            "status": "active",
            "business_id": business.id,
            "branch_id": None,
        },
        "credential": {
            **serialize_integration_credential(credential),
            "token": integration_token,
        },
        "n8n": {
            "api_base_url": api_base_url,
            "business_id": business.id,
            "branch_id": branch.id,
            "authentication": "bearer",
            "write_idempotency_header": "Idempotency-Key",
            "workflow_template": "Agente de POS Propio",
            "endpoints": {
                "restaurant_context": {"method": "GET", "url": f"{integration_base}/context"},
                "yape_qr": {"method": "GET", "url": f"{integration_base}/context/yape-qr"},
                "menu_card_image": {"method": "GET", "url": f"{integration_base}/context/menu-card"},
                "menu": {"method": "GET", "url": f"{integration_base}/context/menu"},
                "inventory": {"method": "GET", "url": f"{integration_base}/context/inventory"},
                "adjust_inventory": {"method": "POST", "url": f"{integration_base}/inventory/{{item_id}}/adjust"},
                "set_product_availability": {
                    "method": "PATCH",
                    "url": f"{integration_base}/context/menu/{{product_id}}/availability",
                },
                "tables": {"method": "GET", "url": f"{integration_base}/context/tables"},
                "reservation_availability": {"method": "GET", "url": f"{integration_base}/context/availability"},
                "create_order_draft": {"method": "POST", "url": f"{integration_base}/orders/draft"},
                "update_order": {"method": "PATCH", "url": f"{integration_base}/orders/{{order_id}}"},
                "confirm_order": {"method": "POST", "url": f"{integration_base}/orders/{{order_id}}/confirm"},
                "confirm_cash_order": {"method": "POST", "url": f"{integration_base}/orders/{{order_id}}/cash-confirm"},
                "payment_evidence": {"method": "POST", "url": f"{integration_base}/orders/{{order_id}}/payment-evidence"},
                "order_status": {"method": "GET", "url": f"{integration_base}/orders/{{order_id}}/status"},
                "request_human": {"method": "POST", "url": f"{integration_base}/orders/{{order_id}}/request-human"},
                "create_reservation": {"method": "POST", "url": f"{integration_base}/reservations"},
                "events": {"method": "GET", "url": f"{integration_base}/events"},
                "ack_event": {"method": "POST", "url": f"{integration_base}/events/{{event_id}}/ack"},
            },
        },
    }


@api.get("/admin/branches/{branch_id}/integration", tags=["superadmin"])
def get_branch_integration_package(
    branch_id: int,
    request: Request,
    response: Response,
    credential_id: int,
    user: AuthContext = Depends(require_roles("superadmin")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, branch_id)
    credential = db.get(IntegrationCredential, credential_id)
    if not credential or credential.branch_id != branch.id or credential.business_id != branch.business_id:
        raise HTTPException(404, "Integration credential not found")
    base = get_settings().public_api_base_url or f"{str(request.base_url).rstrip('/')}/api/v1"
    response.headers["Cache-Control"] = "no-store"
    return {
        "integration": integration_package(base, branch.business_id, branch.id, credential.scopes, credential.profile),
        "credential": serialize_integration_credential(credential),
    }


@api.get("/admin/branches/{branch_id}/agent-context", tags=["superadmin"])
def get_admin_agent_context(
    branch_id: int, response: Response,
    user: AuthContext = Depends(require_roles("superadmin")), db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, branch_id)
    response.headers["Cache-Control"] = "no-store"
    return {"branch_id": branch.id, **agent_context(db, branch)}


@api.get("/admin/onboarding/restaurants/status", tags=["superadmin"])
def restaurant_onboarding_status(
    slug: str,
    response: Response,
    user: AuthContext = Depends(require_roles("superadmin")),
    db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    business = db.scalar(select(Business).where(Business.slug == slug))
    if not business:
        return {"status": "not_found", "business": None}
    owner = db.scalar(select(Membership.id).where(
        Membership.business_id == business.id, Membership.role == "owner", Membership.active.is_(True),
    ))
    credential = db.scalar(select(IntegrationCredential.id).where(IntegrationCredential.business_id == business.id))
    return {"status": "created" if owner and credential else "requires_review", "business": serialize_business(db, business)}


@api.get("/admin/integration-credentials", tags=["admin"])
def list_integration_credentials(
    branch_id: int,
    user: AuthContext = Depends(require_roles("superadmin")),
    db: Session = Depends(get_db),
):
    branch_for_user(db, user, branch_id)
    credentials = db.scalars(
        select(IntegrationCredential)
        .where(IntegrationCredential.branch_id == branch_id)
        .order_by(IntegrationCredential.created_at.desc())
    )
    return [serialize_integration_credential(item) for item in credentials]


@api.post("/admin/integration-credentials", status_code=201, tags=["admin"])
def create_integration_credential(
    payload: IntegrationCredentialCreate,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthContext = Depends(require_roles("superadmin")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, payload.branch_id)
    response.headers["Cache-Control"] = "no-store"
    fingerprint = issuance_fingerprint(payload)
    if idempotency_key is not None:
        validate_operation_key(idempotency_key)
        # Serialize issuance receipts on PostgreSQL without storing the token.
        db.execute(select(Business.id).where(Business.id == branch.business_id).with_for_update()).scalar_one()
        previous = issuance_record(db, user.user_id, branch.business_id, idempotency_key)
        if previous:
            if previous.response_body.get("request_hash") != fingerprint:
                raise HTTPException(409, "La clave de operacion ya se uso con otros datos")
            existing = db.get(IntegrationCredential, previous.response_body["credential_id"])
            if not existing:
                raise HTTPException(409, "La emision requiere revision administrativa")
            response.status_code = 200
            return {**serialize_integration_credential(existing), "operation_id": idempotency_key,
                    "status": "created", "secret_available": False}
    token, prefix, token_hash = issue_integration_token()
    credential = IntegrationCredential(
        business_id=branch.business_id,
        branch_id=branch.id,
        name=payload.name,
        token_prefix=prefix,
        token_hash=token_hash,
        scopes=payload.scopes,
        profile=payload.profile,
        expires_at=payload.expires_at,
        created_by=user.user_id,
    )
    db.add(credential)
    db.flush()
    if idempotency_key is not None:
        db.add(IdempotencyRecord(
            business_id=branch.business_id, scope=operation_scope(user.user_id),
            idempotency_key=idempotency_key, response_code=201,
            response_body={"request_hash": fingerprint, "credential_id": credential.id, "branch_id": branch.id},
        ))
    audit(
        db,
        user,
        "integration_credential.created",
        "integration_credential",
        credential.id,
        branch.business_id,
        {"branch_id": branch.id, "scopes": payload.scopes},
    )
    try:
        db.commit()
    except IntegrityError:
        # The unique receipt also protects databases without row-level locks.
        db.rollback()
        branch = branch_for_user(db, user, payload.branch_id)
        previous = issuance_record(db, user.user_id, branch.business_id, idempotency_key) if idempotency_key else None
        if not previous:
            raise
        if previous.response_body.get("request_hash") != fingerprint:
            raise HTTPException(409, "La clave de operacion ya se uso con otros datos")
        existing = db.get(IntegrationCredential, previous.response_body["credential_id"])
        if not existing:
            raise HTTPException(409, "La emision requiere revision administrativa")
        response.status_code = 200
        return {**serialize_integration_credential(existing), "operation_id": idempotency_key,
                "status": "created", "secret_available": False}
    return {**serialize_integration_credential(credential), "token": token,
            "operation_id": idempotency_key, "status": "created", "secret_available": True}


@api.get("/admin/integration-credentials/operations/{operation_id}", tags=["admin"])
def integration_credential_operation(
    operation_id: str,
    branch_id: int,
    response: Response,
    user: AuthContext = Depends(require_roles("superadmin")),
    db: Session = Depends(get_db),
):
    validate_operation_key(operation_id)
    branch = branch_for_user(db, user, branch_id)
    response.headers["Cache-Control"] = "no-store"
    record = issuance_record(db, user.user_id, branch.business_id, operation_id)
    if not record or record.response_body.get("branch_id") != branch.id:
        return {"operation_id": operation_id, "status": "not_found"}
    credential = db.get(IntegrationCredential, record.response_body["credential_id"])
    return {"operation_id": operation_id, "status": "created" if credential else "requires_review",
            "credential": serialize_integration_credential(credential) if credential else None,
            "secret_available": False}


@api.post("/admin/integration-credentials/{credential_id}/rotate", tags=["admin"])
def rotate_integration_credential(
    credential_id: int,
    response: Response,
    user: AuthContext = Depends(require_roles("superadmin")),
    db: Session = Depends(get_db),
):
    credential = db.get(IntegrationCredential, credential_id)
    if not credential:
        raise HTTPException(status_code=404, detail="Integration credential not found")
    branch_for_user(db, user, credential.branch_id)
    token, prefix, token_hash = issue_integration_token()
    credential.token_prefix = prefix
    credential.token_hash = token_hash
    credential.active = True
    credential.revoked_at = None
    audit(
        db,
        user,
        "integration_credential.rotated",
        "integration_credential",
        credential.id,
        credential.business_id,
    )
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return {**serialize_integration_credential(credential), "token": token}


@api.post("/admin/integration-credentials/{credential_id}/revoke", tags=["admin"])
def revoke_integration_credential(
    credential_id: int,
    user: AuthContext = Depends(require_roles("superadmin")),
    db: Session = Depends(get_db),
):
    credential = db.get(IntegrationCredential, credential_id)
    if not credential:
        raise HTTPException(status_code=404, detail="Integration credential not found")
    branch_for_user(db, user, credential.branch_id)
    credential.active = False
    credential.revoked_at = utcnow()
    audit(
        db,
        user,
        "integration_credential.revoked",
        "integration_credential",
        credential.id,
        credential.business_id,
    )
    db.commit()
    return serialize_integration_credential(credential)


@api.post("/branches/{branch_id}/yape-qr", tags=["branches"])
async def upload_branch_yape_qr(
    branch_id: int,
    file: UploadFile = File(...),
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "branch_manager")),
    db: Session = Depends(get_db),
):
    branch = writable_agent(db, user, branch_id)
    content_type = file.content_type or "application/octet-stream"
    if not content_type.startswith("image/"):
        raise HTTPException(status_code=422, detail="Yape QR must be an image")
    data = await file.read()
    if not data or len(data) > 5 * 1024 * 1024:
        raise HTTPException(status_code=422, detail="Yape QR image must be between 1 byte and 5 MB")
    old_path = branch.yape_qr_storage_path
    branch.yape_qr_storage_path = await store_private_file(
        data,
        file.filename or "yape-qr.png",
        content_type,
        "branch-payment-qr",
    )
    audit(db, user, "branch.yape_qr_updated", "branch", branch.id, branch.business_id)
    branch.version += 1
    new_path = branch.yape_qr_storage_path
    try:
        db.commit()
    except Exception:
        db.rollback()
        await cleanup_unreferenced(db, new_path)
        raise
    await cleanup_unreferenced(db, old_path)
    return serialize_branch(branch)


@api.post("/branches/{branch_id}/menu-card", tags=["branches"])
async def upload_branch_menu_card(
    branch_id: int,
    file: UploadFile = File(...),
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "branch_manager")),
    db: Session = Depends(get_db),
):
    branch = writable_agent(db, user, branch_id)
    content_type = file.content_type or "application/octet-stream"
    if not content_type.startswith("image/"):
        raise HTTPException(status_code=422, detail="La carta debe ser una imagen")
    data = await file.read()
    if not data or len(data) > 10 * 1024 * 1024:
        raise HTTPException(status_code=422, detail="La imagen de la carta debe pesar entre 1 byte y 10 MB")
    old_path = branch.menu_card_storage_path
    branch.menu_card_storage_path = await store_private_file(
        data,
        file.filename or "carta.png",
        content_type,
        "branch-menu-card",
    )
    audit(db, user, "branch.menu_card_updated", "branch", branch.id, branch.business_id)
    set_menu_images(branch, menu_images(branch))
    branch.version += 1
    new_path = branch.menu_card_storage_path
    try:
        db.commit()
    except Exception:
        db.rollback()
        await cleanup_unreferenced(db, new_path)
        raise
    await cleanup_unreferenced(db, old_path)
    return serialize_branch(branch)


@api.get("/branches/{branch_id}/menu-card", tags=["branches"])
async def get_branch_menu_card(
    branch_id: int,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter", "kitchen", "menu_manager", "branch_manager")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, branch_id)
    if not branch.menu_card_storage_path:
        raise HTTPException(status_code=404, detail="La carta no está configurada")
    try:
        data, content_type = await load_private_file(branch.menu_card_storage_path)
    except (FileNotFoundError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=404, detail="No se encontró la imagen de la carta") from exc
    return Response(content=data, media_type=content_type, headers={"Cache-Control": "private, no-store"})


@api.get("/catalog", tags=["catalog"])
def get_catalog(
    branch_id: int,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter", "kitchen", "menu_manager", "branch_manager")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, branch_id)
    catalog = serialize_catalog(db, branch)
    archived_ids = set(db.scalars(select(Product.id).where(
        Product.branch_id == branch.id, Product.archived_at.is_not(None),
    )))
    catalog["products"] = [product for product in catalog["products"] if product["id"] not in archived_ids]
    staff_branch_view(catalog["branch"], user)
    return catalog


@api.get("/catalog/promotions", tags=["catalog"])
def list_promotions(
    branch_id: int,
    include_archived: bool = False,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter", "menu_manager")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, branch_id)
    statement = (
        select(Promotion)
        .where(Promotion.branch_id == branch.id)
        .options(selectinload(Promotion.targets))
        .order_by(Promotion.sort_order, Promotion.name, Promotion.id)
    )
    if not include_archived:
        statement = statement.where(Promotion.archived_at.is_(None))
    return [serialize_promotion(promotion) for promotion in db.scalars(statement)]


@api.post("/catalog/promotions", status_code=201, tags=["catalog"])
def create_promotion(
    payload: PromotionCreate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, payload.branch_id)
    name = payload.name.strip()
    duplicate = db.scalar(
        select(Promotion).where(
            Promotion.branch_id == branch.id,
            Promotion.archived_at.is_(None),
            func.lower(Promotion.name) == name.lower(),
        )
    )
    if duplicate:
        raise HTTPException(status_code=409, detail="Ya existe una promoción con ese nombre")
    _validate_promotion_targets(db, branch, payload.target_scope, payload.target_ids)
    data = payload.model_dump(exclude={"target_ids"})
    data["name"] = name
    promotion = Promotion(business_id=branch.business_id, **data)
    _replace_promotion_targets(promotion, payload.target_scope, payload.target_ids)
    db.add(promotion)
    db.flush()
    audit(db, user, "promotion.created", "promotion", promotion.id, branch.business_id)
    db.commit()
    db.refresh(promotion)
    return serialize_promotion(promotion)


@api.patch("/catalog/promotions/{promotion_id}", tags=["catalog"])
def update_promotion(
    promotion_id: int,
    payload: PromotionUpdate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    promotion = db.scalar(
        select(Promotion)
        .where(Promotion.id == promotion_id)
        .options(selectinload(Promotion.targets))
    )
    if not promotion:
        raise HTTPException(status_code=404, detail="No encontramos esa promoción")
    branch = branch_for_user(db, user, promotion.branch_id)
    changes = payload.model_dump(exclude_unset=True)
    expected_version = changes.pop("expected_version", None)
    assert_version(promotion.version, expected_version)
    current = serialize_promotion(promotion)
    merged = {
        "branch_id": promotion.branch_id,
        "name": current["name"],
        "promotion_type": current["promotion_type"],
        "discount_type": current["discount_type"],
        "discount_value": current["discount_value"],
        "receive_quantity": current["receive_quantity"],
        "pay_quantity": current["pay_quantity"],
        "target_scope": current["target_scope"],
        "target_ids": current["target_ids"],
        "starts_on": current["starts_on"],
        "ends_on": current["ends_on"],
        "weekdays": current["weekdays"],
        "service_channels": current["service_channels"],
        "active": current["active"],
        "sort_order": current["sort_order"],
        **changes,
    }
    try:
        validated = PromotionCreate.model_validate(merged)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors(include_url=False)) from exc
    name = validated.name.strip()
    duplicate = db.scalar(
        select(Promotion).where(
            Promotion.branch_id == branch.id,
            Promotion.id != promotion.id,
            Promotion.archived_at.is_(None),
            func.lower(Promotion.name) == name.lower(),
        )
    )
    if duplicate:
        raise HTTPException(status_code=409, detail="Ya existe una promoción con ese nombre")
    _validate_promotion_targets(db, branch, validated.target_scope, validated.target_ids)
    data = validated.model_dump(exclude={"branch_id", "target_ids"})
    data["name"] = name
    for key, value in data.items():
        setattr(promotion, key, value)
    _replace_promotion_targets(promotion, validated.target_scope, validated.target_ids)
    promotion.version += 1
    audit(db, user, "promotion.updated", "promotion", promotion.id, promotion.business_id)
    db.commit()
    return serialize_promotion(promotion)


@api.post("/catalog/promotions/{promotion_id}/archive", tags=["catalog"])
def archive_promotion(
    promotion_id: int,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    promotion = db.scalar(
        select(Promotion)
        .where(Promotion.id == promotion_id)
        .options(selectinload(Promotion.targets))
    )
    if not promotion:
        raise HTTPException(status_code=404, detail="No encontramos esa promoción")
    branch_for_user(db, user, promotion.branch_id)
    if promotion.archived_at is None:
        promotion.archived_at = utcnow()
        promotion.active = False
        promotion.version += 1
        audit(db, user, "promotion.archived", "promotion", promotion.id, promotion.business_id)
        db.commit()
    return serialize_promotion(promotion)


@api.post("/catalog/promotions/{promotion_id}/restore", tags=["catalog"])
def restore_promotion(
    promotion_id: int,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    promotion = db.scalar(
        select(Promotion)
        .where(Promotion.id == promotion_id)
        .options(selectinload(Promotion.targets))
    )
    if not promotion:
        raise HTTPException(status_code=404, detail="No encontramos esa promoción")
    branch_for_user(db, user, promotion.branch_id)
    if promotion.archived_at is not None:
        promotion.archived_at = None
        promotion.active = False
        promotion.version += 1
        audit(db, user, "promotion.restored", "promotion", promotion.id, promotion.business_id)
        db.commit()
    return serialize_promotion(promotion)


@api.post("/catalog/categories", status_code=201, tags=["catalog"])
def create_category(
    payload: CategoryCreate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, payload.branch_id)
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Escribe el nombre de la categoría")
    duplicate = db.scalar(
        select(Category).where(
            Category.branch_id == branch.id,
            Category.active.is_(True),
            func.lower(Category.name) == name.lower(),
        )
    )
    if duplicate:
        raise HTTPException(status_code=409, detail="Ya existe una categoría con ese nombre")
    category_data = payload.model_dump()
    category_data["name"] = name
    category = Category(business_id=branch.business_id, **category_data)
    db.add(category)
    db.flush()
    audit(db, user, "category.created", "category", category.id, category.business_id)
    db.commit()
    return {
        "id": category.id,
        "name": category.name,
        "color": category.color,
        "sort_order": category.sort_order,
        "active": category.active,
    }


@api.put("/catalog/categories/order", tags=["catalog"])
def update_category_order(
    payload: CategoryOrderUpdate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, payload.branch_id)
    categories = list(
        db.scalars(
            select(Category).where(
                Category.branch_id == branch.id,
                Category.active.is_(True),
            )
        )
    )
    categories_by_id = {category.id: category for category in categories}
    if len(payload.category_ids) != len(set(payload.category_ids)):
        raise HTTPException(status_code=422, detail="Una categoría aparece más de una vez")
    if set(payload.category_ids) != set(categories_by_id):
        raise HTTPException(status_code=422, detail="El orden debe incluir todas las categorías activas")
    for sort_order, category_id in enumerate(payload.category_ids):
        categories_by_id[category_id].sort_order = sort_order
    audit(
        db,
        user,
        "category.reordered",
        "branch",
        branch.id,
        branch.business_id,
        {"category_ids": payload.category_ids},
    )
    db.commit()
    return {
        "category_ids": payload.category_ids,
        "updated": len(payload.category_ids),
    }


@api.patch("/catalog/categories/{category_id}", tags=["catalog"])
async def update_category(
    category_id: int,
    payload: CategoryUpdate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    category = scoped_catalog_entity(db, user, Category, category_id)
    if not category:
        raise catalog_error(
            404,
            "No encontramos esa categoría",
            "CATALOG_RESOURCE_NOT_FOUND",
        )
    changes = payload.model_dump(exclude_unset=True)
    if "name" in changes and changes["name"] is not None:
        changes["name"] = changes["name"].strip()
        if not changes["name"]:
            raise HTTPException(status_code=422, detail="Escribe el nombre de la categoría")
        duplicate = db.scalar(
            select(Category).where(
                Category.branch_id == category.branch_id,
                Category.id != category.id,
                Category.active.is_(True),
                func.lower(Category.name) == changes["name"].lower(),
            )
        )
        if duplicate:
            raise HTTPException(status_code=409, detail="Ya existe una categoría con ese nombre")
    if changes.get("active") is False and category.active:
        category_product_count = db.scalar(
            select(func.count(Product.id)).where(
                Product.branch_id == category.branch_id,
                Product.category_id == category.id,
                Product.available.is_(True),
            )
        ) or 0
        other_active_category_ids = select(Category.id).where(
            Category.branch_id == category.branch_id,
            Category.id != category.id,
            Category.active.is_(True),
        )
        remaining_product_count = db.scalar(
            select(func.count(Product.id)).where(
                Product.branch_id == category.branch_id,
                Product.available.is_(True),
                or_(
                    Product.category_id.is_(None),
                    Product.category_id.in_(other_active_category_ids),
                ),
            )
        ) or 0
        if category_product_count > 0 and remaining_product_count == 0:
            raise catalog_error(
                409,
                "No puedes borrar esta categoría porque contiene los últimos productos del restaurante",
                "CATEGORY_LAST_VISIBLE_PRODUCTS",
            )
    for key, value in changes.items():
        setattr(category, key, value)
    audit(db, user, "category.updated", "category", category.id, category.business_id)
    db.commit()
    result = {
        "id": category.id,
        "branch_id": category.branch_id,
        "name": category.name,
        "color": category.color,
        "sort_order": category.sort_order,
        "active": category.active,
    }
    await hub.broadcast(category.branch_id, "catalog.category_updated", result)
    return result


@api.post("/catalog/products", status_code=201, tags=["catalog"])
def create_product(
    payload: ProductCreate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, payload.branch_id)
    if payload.category_id:
        category = db.get(Category, payload.category_id)
        if not category or category.branch_id != branch.id:
            raise HTTPException(status_code=422, detail="Category does not belong to branch")
    product = Product(business_id=branch.business_id, **payload.model_dump())
    db.add(product)
    audit(db, user, "product.created", "product", None, branch.business_id, {"name": product.name})
    db.commit()
    db.refresh(product)
    return {"id": product.id, "name": product.name, "price": float(product.price), "available": product.available}


@api.put("/catalog/products/order", tags=["catalog"])
def update_product_order(
    payload: ProductOrderUpdate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, payload.branch_id)
    product_scope = [Product.branch_id == branch.id, Product.archived_at.is_(None)]
    if payload.category_id is None:
        product_scope.append(Product.category_id.is_(None))
    else:
        category = db.get(Category, payload.category_id)
        if not category or category.branch_id != branch.id:
            raise HTTPException(status_code=422, detail="La categoría no pertenece a esta sucursal")
        product_scope.append(Product.category_id == payload.category_id)
    products = list(db.scalars(select(Product).where(*product_scope)))
    products_by_id = {product.id: product for product in products}
    if len(payload.product_ids) != len(set(payload.product_ids)):
        raise HTTPException(status_code=422, detail="Un producto aparece más de una vez")
    if set(payload.product_ids) != set(products_by_id):
        raise HTTPException(status_code=422, detail="El orden debe incluir todos los productos de la categoría")
    for sort_order, product_id in enumerate(payload.product_ids):
        products_by_id[product_id].sort_order = sort_order
    audit(
        db,
        user,
        "product.reordered",
        "branch",
        branch.id,
        branch.business_id,
        {"category_id": payload.category_id, "product_ids": payload.product_ids},
    )
    db.commit()
    return {"product_ids": payload.product_ids, "updated": len(payload.product_ids)}


@api.patch("/catalog/products/{product_id}", tags=["catalog"])
def update_product(
    product_id: int,
    payload: ProductUpdate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    product = locked_pos_product(db, user, product_id)
    changes = payload.model_dump(exclude_unset=True)
    if "category_id" in changes and changes["category_id"] is not None:
        category = db.get(Category, changes["category_id"])
        if not category or category.branch_id != product.branch_id:
            raise HTTPException(status_code=422, detail="Category does not belong to branch")
    availability_changed = "available" in changes and changes["available"] != product.available
    for key, value in changes.items():
        setattr(product, key, value)
    if availability_changed:
        set_product_availability(db, product, product.available)
    audit(db, user, "product.updated", "product", product.id, product.business_id)
    db.commit()
    return {
        "id": product.id,
        "name": product.name,
        "price": float(product.price),
        "product_type": product.product_type,
        "available": product.available,
        "service_channels": product.service_channels,
    }


@api.delete("/catalog/products/{product_id}", status_code=204, tags=["catalog"])
async def archive_product(
    product_id: int,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    product = locked_pos_product(db, user, product_id, include_archived=True)
    branch_for_user(db, user, product.branch_id)
    if product.archived_at is None:
        product.archived_at = utcnow()
        set_product_availability(db, product, False)
        audit(db, user, "product.archived", "product", product.id, product.business_id)
        event = {"id": product.id, "branch_id": product.branch_id}
        db.commit()
        await hub.broadcast(event["branch_id"], "catalog.product_archived", event)
    return Response(status_code=204)


@api.post("/catalog/products/{product_id}/image", tags=["catalog"])
async def upload_product_image(
    product_id: int,
    file: UploadFile = File(...),
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    product = locked_pos_product(db, user, product_id)
    data = await file.read(PRODUCT_IMAGE_MAX_BYTES + 1)
    await file.close()
    content_type, extension = validate_product_image(data, file.content_type)
    old_storage_path = product.image_storage_path
    product.image_storage_path = await store_private_file(
        data,
        f"product-{product.id}.{extension}",
        content_type,
        category="product-images",
    )
    product.image_url = None
    audit(db, user, "product.image_updated", "product", product.id, product.business_id)
    db.commit()
    db.refresh(product)
    if old_storage_path:
        try:
            await delete_private_file(old_storage_path)
        except (FileNotFoundError, httpx.HTTPError, OSError):
            pass
    return {"id": product.id, "image_url": product_image_url(product)}


@api.delete("/catalog/products/{product_id}/image", status_code=204, tags=["catalog"])
async def delete_product_image(
    product_id: int,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    product = locked_pos_product(db, user, product_id)
    old_storage_path = product.image_storage_path
    product.image_storage_path = None
    product.image_url = None
    audit(db, user, "product.image_deleted", "product", product.id, product.business_id)
    db.commit()
    if old_storage_path:
        try:
            await delete_private_file(old_storage_path)
        except (FileNotFoundError, httpx.HTTPError, OSError):
            pass
    return Response(status_code=204)


@api.post("/catalog/products/{product_id}/variants", status_code=201, tags=["catalog"])
def create_product_variant(
    product_id: int,
    payload: ProductVariantCreate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    branch_for_user(db, user, product.branch_id)
    product = locked_pos_product(db, user, product_id)
    duplicate = db.scalar(
        select(ProductVariant).where(
            ProductVariant.product_id == product.id,
            func.lower(ProductVariant.name) == payload.name.strip().lower(),
        )
    )
    if duplicate:
        raise HTTPException(status_code=409, detail="A variant with that name already exists")
    variant = ProductVariant(product_id=product.id, available=product.available, **payload.model_dump())
    db.add(variant)
    db.flush()
    audit(db, user, "product.variant_created", "product_variant", variant.id, product.business_id)
    db.commit()
    return {
        "id": variant.id,
        "name": variant.name,
        "price_delta": float(variant.price_delta),
        "active": variant.active,
        "available": variant.available,
    }


@api.patch("/catalog/variants/{variant_id}", tags=["catalog"])
def update_product_variant(
    variant_id: int,
    payload: ProductVariantUpdate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    variant = db.get(ProductVariant, variant_id)
    if not variant:
        raise HTTPException(status_code=404, detail="Variant not found")
    product = locked_variant_product(db, user, variant)
    changes = payload.model_dump(exclude_unset=True)
    if changes.get("name"):
        duplicate = db.scalar(
            select(ProductVariant).where(
                ProductVariant.product_id == product.id,
                ProductVariant.id != variant.id,
                func.lower(ProductVariant.name) == changes["name"].strip().lower(),
            )
        )
        if duplicate:
            raise HTTPException(status_code=409, detail="A variant with that name already exists")
    for key, value in changes.items():
        setattr(variant, key, value)
    sync_variant_availability(db, product)
    audit(db, user, "product.variant_updated", "product_variant", variant.id, product.business_id)
    db.commit()
    return {
        "id": variant.id,
        "name": variant.name,
        "price_delta": float(variant.price_delta),
        "active": variant.active,
        "available": variant.available,
    }


@api.delete("/catalog/variants/{variant_id}", status_code=204, tags=["catalog"])
def archive_product_variant(
    variant_id: int,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    variant = db.get(ProductVariant, variant_id)
    if not variant:
        raise HTTPException(status_code=404, detail="Variant not found")
    product = locked_variant_product(db, user, variant)
    variant.active = False
    sync_variant_availability(db, product)
    audit(db, user, "product.variant_archived", "product_variant", variant.id, product.business_id)
    db.commit()
    return Response(status_code=204)


def _serialize_modifier_group(db: Session, group: ModifierGroup) -> dict:
    modifiers = list(
        db.scalars(
            select(Modifier)
            .where(Modifier.group_id == group.id)
            .order_by(Modifier.sort_order, Modifier.name, Modifier.id)
        )
    )
    return {
        "id": group.id,
        "branch_id": group.branch_id,
        "name": group.name,
        "internal_label": group.internal_label,
        "minimum": group.minimum,
        "maximum": group.maximum,
        "required": group.required,
        "allow_repeats": group.allow_repeats,
        "max_per_option": group.max_per_option,
        "sort_order": group.sort_order,
        "modifiers": [
            {
                "id": modifier.id,
                "name": modifier.name,
                "price_delta": float(modifier.price_delta),
                "active": modifier.active,
                "available": modifier.available,
                "sort_order": modifier.sort_order,
            }
            for modifier in modifiers
        ],
    }


def _sync_modifier_options(db: Session, group: ModifierGroup, options: list) -> None:
    normalized_names: set[str] = set()
    for option in options:
        normalized = option.name.strip().casefold()
        if not normalized:
            raise HTTPException(status_code=422, detail="Completa el nombre de todas las opciones")
        if normalized in normalized_names:
            raise HTTPException(status_code=422, detail="Las opciones deben tener nombres diferentes")
        normalized_names.add(normalized)

    existing = list(db.scalars(select(Modifier).where(Modifier.group_id == group.id)))
    existing_by_id = {modifier.id: modifier for modifier in existing}
    existing_by_name = {modifier.name.strip().casefold(): modifier for modifier in existing}
    retained_ids: set[int] = set()

    for index, option in enumerate(options):
        modifier = None
        if option.id is not None:
            modifier = existing_by_id.get(option.id)
            if modifier is None:
                raise HTTPException(status_code=422, detail="Una opción no pertenece a esta personalización")
        if modifier is None:
            modifier = existing_by_name.get(option.name.strip().casefold())
        if modifier is None:
            modifier = Modifier(group_id=group.id, name=option.name.strip())
            db.add(modifier)
            db.flush()

        modifier.name = option.name.strip()
        modifier.price_delta = option.price_delta
        modifier.active = option.active
        modifier.sort_order = option.sort_order if option.sort_order is not None else index
        retained_ids.add(modifier.id)

    for modifier in existing:
        if modifier.id not in retained_ids:
            modifier.active = False
    db.flush()


def _validate_modifier_group_configuration(
    *,
    name: str,
    minimum: int,
    maximum: int | None,
    allow_repeats: bool,
    max_per_option: int | None,
    active_option_count: int | None = None,
) -> str:
    normalized_name = name.strip()
    if not normalized_name:
        raise HTTPException(status_code=422, detail="Escribe el nombre de la personalización")
    if maximum is not None and maximum < minimum:
        raise HTTPException(status_code=422, detail="El máximo no puede ser menor que el mínimo")
    if active_option_count is not None:
        if active_option_count == 0:
            raise HTTPException(status_code=422, detail="Agrega al menos una opción activa")
        if not allow_repeats and minimum > active_option_count:
            raise HTTPException(
                status_code=422,
                detail="El mínimo no puede superar la cantidad de opciones activas",
            )
        if allow_repeats and max_per_option is not None and minimum > active_option_count * max_per_option:
            raise HTTPException(
                status_code=422,
                detail="El mínimo no puede alcanzarse con el máximo permitido por opción",
            )
    return normalized_name


@api.put("/catalog/modifier-groups/order", tags=["catalog"])
def update_modifier_group_order(
    payload: ModifierGroupOrderUpdate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, payload.branch_id)
    groups = list(
        db.scalars(
            select(ModifierGroup).where(
                ModifierGroup.business_id == branch.business_id,
                ModifierGroup.branch_id == branch.id,
            )
        )
    )
    groups_by_id = {group.id: group for group in groups}
    if len(payload.group_ids) != len(set(payload.group_ids)):
        raise HTTPException(status_code=422, detail="Una personalización aparece más de una vez")
    if set(payload.group_ids) != set(groups_by_id):
        raise HTTPException(status_code=422, detail="El orden debe incluir todas las personalizaciones")
    for sort_order, group_id in enumerate(payload.group_ids):
        groups_by_id[group_id].sort_order = sort_order
    audit(
        db,
        user,
        "modifier_group.reordered",
        "branch",
        branch.id,
        branch.business_id,
        {"group_ids": payload.group_ids},
    )
    db.commit()
    return {"group_ids": payload.group_ids, "updated": len(payload.group_ids)}


@api.post("/catalog/modifier-groups", status_code=201, tags=["catalog"])
def create_modifier_group(
    payload: ModifierGroupCreate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, payload.branch_id)
    minimum = max(payload.minimum, 1 if payload.required else 0)
    max_per_option = payload.max_per_option if payload.allow_repeats else None
    active_option_count = (
        sum(1 for option in payload.modifiers if option.active)
        if payload.modifiers is not None
        else None
    )
    name = _validate_modifier_group_configuration(
        name=payload.name,
        minimum=minimum,
        maximum=payload.maximum,
        allow_repeats=payload.allow_repeats,
        max_per_option=max_per_option,
        active_option_count=active_option_count,
    )
    duplicate = db.scalar(
        select(ModifierGroup).where(
            ModifierGroup.branch_id == branch.id,
            func.lower(ModifierGroup.name) == name.lower(),
        )
    )
    if duplicate:
        raise HTTPException(status_code=409, detail="Ya existe una personalización con ese nombre")
    group_data = payload.model_dump(exclude={"modifiers"})
    group_data["name"] = name
    group_data["minimum"] = minimum
    group_data["required"] = minimum > 0
    group_data["max_per_option"] = max_per_option
    if group_data.get("internal_label") is not None:
        group_data["internal_label"] = group_data["internal_label"].strip() or None
    group = ModifierGroup(
        business_id=branch.business_id,
        **group_data,
    )
    db.add(group)
    db.flush()
    if payload.modifiers is not None:
        _sync_modifier_options(db, group, payload.modifiers)
    audit(db, user, "modifier_group.created", "modifier_group", group.id, branch.business_id)
    db.commit()
    return _serialize_modifier_group(db, group)


@api.patch("/catalog/modifier-groups/{group_id}", tags=["catalog"])
def update_modifier_group(
    group_id: int,
    payload: ModifierGroupUpdate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    group = db.get(ModifierGroup, group_id)
    if not group or group.branch_id is None:
        raise HTTPException(status_code=404, detail="No encontramos esa personalización")
    branch_for_user(db, user, group.branch_id)
    options = payload.modifiers if "modifiers" in payload.model_fields_set else None
    changes = payload.model_dump(exclude_unset=True, exclude={"modifiers"})
    minimum = changes.get("minimum", group.minimum)
    maximum = changes.get("maximum", group.maximum)
    required = changes.get("required", group.required)
    allow_repeats = changes.get("allow_repeats", group.allow_repeats)
    max_per_option = changes.get("max_per_option", group.max_per_option) if allow_repeats else None
    minimum = max(minimum, 1 if required else 0)
    active_option_count = None
    if options is not None:
        active_option_count = sum(1 for option in options if option.active)
    elif {"minimum", "maximum", "required", "allow_repeats", "max_per_option"}.intersection(changes):
        active_option_count = db.scalar(
            select(func.count(Modifier.id)).where(
                Modifier.group_id == group.id,
                Modifier.active.is_(True),
            )
        )
    name = _validate_modifier_group_configuration(
        name=changes.get("name", group.name),
        minimum=minimum,
        maximum=maximum,
        allow_repeats=allow_repeats,
        max_per_option=max_per_option,
        active_option_count=active_option_count,
    )
    changes["minimum"] = minimum
    changes["required"] = minimum > 0
    changes["max_per_option"] = max_per_option
    if "name" in changes:
        changes["name"] = name
        duplicate = db.scalar(
            select(ModifierGroup).where(
                ModifierGroup.branch_id == group.branch_id,
                ModifierGroup.id != group.id,
                func.lower(ModifierGroup.name) == name.lower(),
            )
        )
        if duplicate:
            raise HTTPException(status_code=409, detail="Ya existe una personalización con ese nombre")
    if "internal_label" in changes and changes["internal_label"] is not None:
        changes["internal_label"] = changes["internal_label"].strip() or None
    for key, value in changes.items():
        setattr(group, key, value)
    if options is not None:
        _sync_modifier_options(db, group, options)
    audit(db, user, "modifier_group.updated", "modifier_group", group.id, group.business_id)
    db.commit()
    return _serialize_modifier_group(db, group)


@api.delete("/catalog/modifier-groups/{group_id}", status_code=204, tags=["catalog"])
def delete_modifier_group(
    group_id: int,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    group = db.get(ModifierGroup, group_id)
    if not group or group.branch_id is None:
        raise HTTPException(status_code=404, detail="Modifier group not found")
    branch_for_user(db, user, group.branch_id)
    business_id = group.business_id
    affected_products = list(
        db.execute(
            select(Product.id, Product.name)
            .join(ProductModifierGroup, ProductModifierGroup.product_id == Product.id)
            .where(ProductModifierGroup.group_id == group.id)
            .order_by(Product.name, Product.id)
        ).all()
    )
    modifier_ids = list(
        db.scalars(
            select(Modifier.id)
            .where(Modifier.group_id == group.id)
            .order_by(Modifier.sort_order, Modifier.id)
        )
    )
    db.delete(group)
    audit(
        db,
        user,
        "modifier_group.deleted",
        "modifier_group",
        group_id,
        business_id,
        {
            "name": group.name,
            "detached_product_count": len(affected_products),
            "detached_products": [
                {"id": product_id, "name": product_name}
                for product_id, product_name in affected_products
            ],
            "deleted_modifier_ids": modifier_ids,
        },
        branch_id=group.branch_id,
    )
    db.commit()
    return Response(status_code=204)


@api.post("/catalog/modifier-groups/{group_id}/modifiers", status_code=201, tags=["catalog"])
def create_modifier(
    group_id: int,
    payload: ModifierCreate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    group = db.get(ModifierGroup, group_id)
    if not group or group.branch_id is None:
        raise HTTPException(status_code=404, detail="Modifier group not found")
    branch_for_user(db, user, group.branch_id)
    duplicate = db.scalar(
        select(Modifier).where(
            Modifier.group_id == group.id,
            func.lower(Modifier.name) == payload.name.strip().lower(),
        )
    )
    if duplicate:
        raise HTTPException(status_code=409, detail="A modifier with that name already exists")
    modifier = Modifier(group_id=group.id, **payload.model_dump())
    db.add(modifier)
    db.flush()
    audit(db, user, "modifier.created", "modifier", modifier.id, group.business_id)
    db.commit()
    return {
        "id": modifier.id,
        "name": modifier.name,
        "price_delta": float(modifier.price_delta),
        "active": modifier.active,
        "sort_order": modifier.sort_order,
    }


@api.patch("/catalog/modifiers/{modifier_id}", tags=["catalog"])
def update_modifier(
    modifier_id: int,
    payload: ModifierUpdate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    modifier = db.get(Modifier, modifier_id)
    group = db.get(ModifierGroup, modifier.group_id) if modifier else None
    if not modifier or not group or group.branch_id is None:
        raise HTTPException(status_code=404, detail="Modifier not found")
    branch_for_user(db, user, group.branch_id)
    changes = payload.model_dump(exclude_unset=True)
    if changes.get("name"):
        duplicate = db.scalar(
            select(Modifier).where(
                Modifier.group_id == group.id,
                Modifier.id != modifier.id,
                func.lower(Modifier.name) == changes["name"].strip().lower(),
            )
        )
        if duplicate:
            raise HTTPException(status_code=409, detail="A modifier with that name already exists")
    for key, value in changes.items():
        setattr(modifier, key, value)
    audit(db, user, "modifier.updated", "modifier", modifier.id, group.business_id)
    db.commit()
    return {
        "id": modifier.id,
        "name": modifier.name,
        "price_delta": float(modifier.price_delta),
        "active": modifier.active,
        "sort_order": modifier.sort_order,
    }


@api.delete("/catalog/modifiers/{modifier_id}", status_code=204, tags=["catalog"])
def archive_modifier(
    modifier_id: int,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    modifier = db.get(Modifier, modifier_id)
    group = db.get(ModifierGroup, modifier.group_id) if modifier else None
    if not modifier or not group or group.branch_id is None:
        raise HTTPException(status_code=404, detail="Modifier not found")
    branch_for_user(db, user, group.branch_id)
    modifier.active = False
    audit(db, user, "modifier.archived", "modifier", modifier.id, group.business_id)
    db.commit()
    return Response(status_code=204)


@api.put("/catalog/products/{product_id}/modifier-groups", tags=["catalog"])
def replace_product_modifier_groups(
    product_id: int,
    payload: ProductModifierGroupsReplace,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    branch_for_user(db, user, product.branch_id)
    group_ids = list(dict.fromkeys(payload.group_ids))
    groups = (
        list(db.scalars(select(ModifierGroup).where(ModifierGroup.id.in_(group_ids))))
        if group_ids
        else []
    )
    if len(groups) != len(group_ids) or any(
        group.business_id != product.business_id or group.branch_id != product.branch_id
        for group in groups
    ):
        raise HTTPException(status_code=422, detail="Every modifier group must belong to the product branch")
    for link in db.scalars(
        select(ProductModifierGroup).where(ProductModifierGroup.product_id == product.id)
    ):
        db.delete(link)
    for group_id in group_ids:
        db.add(ProductModifierGroup(product_id=product.id, group_id=group_id))
    audit(
        db,
        user,
        "product.modifier_groups_replaced",
        "product",
        product.id,
        product.business_id,
        {"group_ids": group_ids},
    )
    db.commit()
    return {"product_id": product.id, "group_ids": group_ids}


@api.patch("/catalog/products/{product_id}/availability", tags=["catalog"])
async def update_product_availability(
    product_id: int,
    payload: ProductAvailabilityUpdate,
    user: AuthContext = Depends(
        require_roles("superadmin", "owner", "manager", "menu_manager", "cashier", "waiter", "kitchen")
    ),
    db: Session = Depends(get_db),
):
    product = locked_pos_product(db, user, product_id)
    previous = product.available
    set_product_availability(db, product, payload.available)
    result = {
        "id": product.id,
        "branch_id": product.branch_id,
        "name": product.name,
        "price": float(product.price),
        "available": product.available,
    }
    if previous != product.available:
        audit(
            db,
            user,
            "product.availability_changed",
            "product",
            product.id,
            product.business_id,
            {"previous": previous, "available": product.available},
        )
    db.commit()
    await hub.broadcast(product.branch_id, "catalog.availability_updated", result)
    return result


@api.patch("/catalog/variants/{variant_id}/availability", tags=["catalog"])
async def update_variant_availability(
    variant_id: int,
    payload: ProductAvailabilityUpdate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager", "cashier", "waiter", "kitchen")),
    db: Session = Depends(get_db),
):
    variant = db.get(ProductVariant, variant_id)
    if not variant:
        raise HTTPException(404, "No encontramos esa variante")
    product = locked_variant_product(db, user, variant)
    if not variant.active:
        raise HTTPException(404, "No encontramos esa variante")
    previous = variant.available
    variant.available = payload.available
    sync_variant_availability(db, product)
    result = {"id": variant.id, "kind": "variant", "branch_id": product.branch_id,
              "product_id": product.id, "available": variant.available, "product_available": product.available}
    if previous != variant.available:
        audit(db, user, "variant.availability_changed", "product_variant", variant.id, product.business_id,
              {"previous": previous, **result})
    db.commit()
    await hub.broadcast(product.branch_id, "catalog.availability_updated", result)
    return result


@api.patch("/catalog/modifiers/{modifier_id}/availability", tags=["catalog"])
async def update_modifier_availability(
    modifier_id: int,
    payload: ProductAvailabilityUpdate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager", "cashier", "waiter", "kitchen")),
    db: Session = Depends(get_db),
):
    modifier = db.get(Modifier, modifier_id)
    group = db.get(ModifierGroup, modifier.group_id) if modifier else None
    if not modifier or not modifier.active or not group or group.branch_id is None:
        raise HTTPException(404, "No encontramos esa opción")
    branch_for_user(db, user, group.branch_id)
    previous = modifier.available
    modifier.available = payload.available
    result = {"id": modifier.id, "kind": "modifier", "branch_id": group.branch_id,
              "group_id": group.id, "available": modifier.available}
    if previous != modifier.available:
        audit(db, user, "modifier.availability_changed", "modifier", modifier.id, group.business_id,
              {"previous": previous, **result})
    db.commit()
    await hub.broadcast(group.branch_id, "catalog.availability_updated", result)
    return result


@api.post("/catalog/import-csv", tags=["catalog"])
async def import_catalog_csv(
    branch_id: int,
    file: UploadFile = File(...),
    dry_run: bool = Query(default=True),
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, branch_id)
    raw = await file.read()
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Catalog CSV exceeds 5 MB")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=422, detail="Catalog CSV must use UTF-8 encoding") from exc
    reader = csv.DictReader(io.StringIO(text))
    required = {"sku", "name", "category", "price"}
    if not reader.fieldnames or not required.issubset(set(reader.fieldnames)):
        raise HTTPException(
            status_code=422,
            detail="CSV columns required: sku,name,category,price",
        )

    parsed: list[dict] = []
    errors: list[dict] = []
    seen_skus: set[str] = set()
    archived_skus = set(db.scalars(select(Product.sku).where(
        Product.branch_id == branch.id, Product.archived_at.is_not(None),
    )))
    for row_number, row in enumerate(reader, start=2):
        try:
            sku = (row.get("sku") or "").strip()
            name = (row.get("name") or "").strip()
            category_name = (row.get("category") or "").strip()
            if not sku or not name or not category_name:
                raise ValueError("sku, name and category cannot be empty")
            if sku in seen_skus:
                raise ValueError("duplicate sku in CSV")
            if sku in archived_skus:
                raise ValueError("El código pertenece a un producto eliminado")
            seen_skus.add(sku)
            price = money(row.get("price"))
            if price <= 0:
                raise ValueError("price must be greater than zero")
            stock_raw = (row.get("stock_quantity") or "").strip()
            stock_quantity = Decimal(stock_raw) if stock_raw else None
            if stock_quantity is not None and stock_quantity < 0:
                raise ValueError("stock_quantity cannot be negative")
            recipe_raw = (row.get("recipe_quantity") or "").strip()
            recipe_quantity = Decimal(recipe_raw) if recipe_raw else Decimal("1")
            if recipe_quantity <= 0:
                raise ValueError("recipe_quantity must be greater than zero")
            parsed.append(
                {
                    "sku": sku,
                    "name": name,
                    "category": category_name,
                    "price": price,
                    "description": (row.get("description") or "").strip() or None,
                    "available": (row.get("available") or "true").strip().lower() not in {"0", "false", "no"},
                    "preparation_station": (row.get("preparation_station") or "kitchen").strip() or "kitchen",
                    "stock_quantity": stock_quantity,
                    "stock_unit": (row.get("stock_unit") or "unit").strip() or "unit",
                    "minimum_stock": Decimal((row.get("minimum_stock") or "0").strip() or "0"),
                    "recipe_quantity": recipe_quantity,
                }
            )
        except (ValueError, ArithmeticError) as exc:
            errors.append({"row": row_number, "sku": row.get("sku"), "error": str(exc)})

    preview = {
        "dry_run": dry_run,
        "rows": len(parsed) + len(errors),
        "valid_rows": len(parsed),
        "errors": errors,
        "preview": [
            {**row, "price": float(row["price"]), "stock_quantity": float(row["stock_quantity"]) if row["stock_quantity"] is not None else None}
            for row in parsed[:20]
        ],
    }
    if dry_run or errors:
        if errors and not dry_run:
            raise HTTPException(status_code=422, detail=preview)
        return preview

    categories = {
        item.name.lower(): item
        for item in db.scalars(select(Category).where(Category.branch_id == branch.id))
    }
    created = 0
    updated = 0
    for row in parsed:
        category = categories.get(row["category"].lower())
        if not category:
            category = Category(
                business_id=branch.business_id,
                branch_id=branch.id,
                name=row["category"],
            )
            db.add(category)
            db.flush()
            categories[row["category"].lower()] = category
        product = db.scalar(select(Product).where(
            Product.branch_id == branch.id, Product.sku == row["sku"],
        ).with_for_update())
        if product is not None and product.archived_at is not None:
            raise HTTPException(409, "El código pertenece a un producto eliminado")
        if not product:
            product = Product(
                business_id=branch.business_id,
                branch_id=branch.id,
                sku=row["sku"],
                name=row["name"],
                price=row["price"],
            )
            db.add(product)
            created += 1
        else:
            updated += 1
        product.category_id = category.id
        product.name = row["name"]
        product.description = row["description"]
        product.price = row["price"]
        set_product_availability(db, product, row["available"])
        product.preparation_station = row["preparation_station"]
        product.track_stock = row["stock_quantity"] is not None
        db.flush()

        if row["stock_quantity"] is not None:
            inventory_sku = f"STOCK-{row['sku']}"
            inventory = db.scalar(
                select(InventoryItem).where(
                    InventoryItem.branch_id == branch.id,
                    InventoryItem.sku == inventory_sku,
                )
            )
            if not inventory:
                inventory = InventoryItem(
                    business_id=branch.business_id,
                    branch_id=branch.id,
                    sku=inventory_sku,
                    name=f"Stock {row['name']}",
                    unit=row["stock_unit"],
                    quantity=row["stock_quantity"],
                    minimum_stock=row["minimum_stock"],
                )
                db.add(inventory)
                db.flush()
                delta = row["stock_quantity"]
            else:
                delta = row["stock_quantity"] - Decimal(str(inventory.quantity))
                inventory.name = f"Stock {row['name']}"
                inventory.unit = row["stock_unit"]
                inventory.quantity = row["stock_quantity"]
                inventory.minimum_stock = row["minimum_stock"]
                inventory.version += 1
            if delta:
                db.add(
                    StockMovement(
                        business_id=branch.business_id,
                        branch_id=branch.id,
                        inventory_item_id=inventory.id,
                        movement_type="catalog_import",
                        quantity_delta=delta,
                        balance_after=inventory.quantity,
                        reference_type="product",
                        reference_id=str(product.id),
                        created_by=user.user_id,
                    )
                )
            for component in db.scalars(select(RecipeItem).where(RecipeItem.product_id == product.id)):
                db.delete(component)
            db.add(
                RecipeItem(
                    product_id=product.id,
                    inventory_item_id=inventory.id,
                    quantity=row["recipe_quantity"],
                )
            )

    audit(
        db,
        user,
        "catalog.csv_imported",
        "branch",
        branch.id,
        branch.business_id,
        {"created": created, "updated": updated},
    )
    db.commit()
    return {**preview, "dry_run": False, "created": created, "updated": updated}


@api.get("/catalog/ingredients", tags=["catalog"])
def list_catalog_ingredients(
    branch_id: int,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    branch_for_user(db, user, branch_id)
    return [
        {
            "id": item.id,
            "sku": item.sku,
            "name": item.name,
            "unit": item.unit,
            "active": item.active,
        }
        for item in db.scalars(
            select(InventoryItem)
            .where(InventoryItem.branch_id == branch_id)
            .order_by(InventoryItem.name, InventoryItem.id)
        )
    ]


@api.post("/catalog/ingredients", status_code=201, tags=["catalog"])
def create_catalog_ingredient(
    payload: IngredientCreate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, payload.branch_id)
    duplicate = db.scalar(
        select(InventoryItem).where(
            InventoryItem.branch_id == branch.id,
            InventoryItem.sku == payload.sku,
        )
    )
    if duplicate:
        raise HTTPException(status_code=409, detail="An ingredient with that SKU already exists")
    ingredient = InventoryItem(
        business_id=branch.business_id,
        branch_id=branch.id,
        sku=payload.sku,
        name=payload.name,
        unit=payload.unit,
        quantity=Decimal("0"),
        minimum_stock=Decimal("0"),
        unit_cost=Decimal("0"),
    )
    db.add(ingredient)
    db.flush()
    audit(db, user, "ingredient.created", "inventory_item", ingredient.id, branch.business_id)
    db.commit()
    return {
        "id": ingredient.id,
        "sku": ingredient.sku,
        "name": ingredient.name,
        "unit": ingredient.unit,
        "active": ingredient.active,
    }


@api.patch("/catalog/ingredients/{ingredient_id}", tags=["catalog"])
def update_catalog_ingredient(
    ingredient_id: int,
    payload: IngredientUpdate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    ingredient = db.get(InventoryItem, ingredient_id)
    if not ingredient:
        raise HTTPException(status_code=404, detail="Ingredient not found")
    branch_for_user(db, user, ingredient.branch_id)
    changes = payload.model_dump(exclude_unset=True)
    if changes.get("sku"):
        duplicate = db.scalar(
            select(InventoryItem).where(
                InventoryItem.branch_id == ingredient.branch_id,
                InventoryItem.id != ingredient.id,
                InventoryItem.sku == changes["sku"],
            )
        )
        if duplicate:
            raise HTTPException(status_code=409, detail="An ingredient with that SKU already exists")
    for key, value in changes.items():
        setattr(ingredient, key, value)
    audit(db, user, "ingredient.updated", "inventory_item", ingredient.id, ingredient.business_id)
    db.commit()
    return {
        "id": ingredient.id,
        "sku": ingredient.sku,
        "name": ingredient.name,
        "unit": ingredient.unit,
        "active": ingredient.active,
    }


@api.get("/inventory", tags=["inventory"])
def list_inventory(
    branch_id: int,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager")),
    db: Session = Depends(get_db),
):
    branch_for_user(db, user, branch_id)
    items = list(db.scalars(select(InventoryItem).where(InventoryItem.branch_id == branch_id).order_by(InventoryItem.name)))
    return [serialize_inventory(item) for item in items]


@api.post("/inventory", status_code=201, tags=["inventory"])
def create_inventory_item(
    payload: InventoryItemCreate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, payload.branch_id)
    item = InventoryItem(business_id=branch.business_id, **payload.model_dump())
    db.add(item)
    db.flush()
    if item.quantity:
        db.add(
            StockMovement(
                business_id=item.business_id,
                branch_id=item.branch_id,
                inventory_item_id=item.id,
                movement_type="initial",
                quantity_delta=item.quantity,
                balance_after=item.quantity,
                created_by=user.user_id,
            )
        )
    audit(db, user, "inventory.created", "inventory_item", item.id, item.business_id)
    db.commit()
    return serialize_inventory(item)


@api.post("/inventory/{item_id}/adjust", tags=["inventory"])
async def adjust_inventory(
    item_id: int,
    payload: StockAdjustment,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager")),
    db: Session = Depends(get_db),
):
    item = db.scalar(select(InventoryItem).where(InventoryItem.id == item_id).with_for_update())
    if not item:
        raise HTTPException(status_code=404, detail="Inventory item not found")
    branch_for_user(db, user, item.branch_id)
    assert_version(item.version, payload.expected_version)
    item.quantity = Decimal(str(item.quantity)) + payload.quantity_delta
    item.version += 1
    db.add(
        StockMovement(
            business_id=item.business_id,
            branch_id=item.branch_id,
            inventory_item_id=item.id,
            movement_type=payload.movement_type,
            quantity_delta=payload.quantity_delta,
            balance_after=item.quantity,
            note=payload.note,
            created_by=user.user_id,
        )
    )
    audit(db, user, "inventory.adjusted", "inventory_item", item.id, item.business_id)
    db.commit()
    result = serialize_inventory(item)
    await hub.broadcast(item.branch_id, "inventory.updated", result)
    return result


@api.put("/catalog/products/{product_id}/recipe", tags=["inventory"])
def replace_recipe(
    product_id: int,
    payload: RecipeReplace,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    branch_for_user(db, user, product.branch_id)
    for existing in db.scalars(select(RecipeItem).where(RecipeItem.product_id == product.id)):
        db.delete(existing)
    for component in payload.components:
        item = db.get(InventoryItem, component.inventory_item_id)
        if not item or item.branch_id != product.branch_id:
            raise HTTPException(status_code=422, detail="Recipe inventory item does not belong to branch")
        db.add(RecipeItem(product_id=product.id, **component.model_dump()))
    product.track_stock = bool(payload.components)
    audit(db, user, "product.recipe_replaced", "product", product.id, product.business_id)
    db.commit()
    return {"product_id": product.id, "components": payload.model_dump(mode="json")["components"]}


@api.put("/catalog/products/{product_id}/combo", tags=["catalog"])
def replace_combo(
    product_id: int,
    payload: ComboReplace,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "menu_manager")),
    db: Session = Depends(get_db),
):
    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    branch_for_user(db, user, product.branch_id)
    component_ids = [component.product_id for component in payload.components]
    if len(component_ids) != len(set(component_ids)):
        raise HTTPException(status_code=422, detail="A combo cannot repeat the same component")
    if product.id in component_ids:
        raise HTTPException(status_code=422, detail="A product cannot contain itself")
    components = (
        list(db.scalars(select(Product).where(Product.id.in_(component_ids))))
        if component_ids
        else []
    )
    if len(components) != len(component_ids) or any(
        component.branch_id != product.branch_id for component in components
    ):
        raise HTTPException(status_code=422, detail="Every combo component must belong to the product branch")
    if any(component.product_type == "combo" for component in components):
        raise HTTPException(status_code=422, detail="Nested combos are not supported")
    for existing in db.scalars(select(ComboItem).where(ComboItem.product_id == product.id)):
        db.delete(existing)
    for component in payload.components:
        db.add(
            ComboItem(
                product_id=product.id,
                component_product_id=component.product_id,
                quantity=component.quantity,
                sort_order=component.sort_order,
            )
        )
    product.product_type = "combo" if payload.components else "standard"
    audit(
        db,
        user,
        "product.combo_replaced",
        "product",
        product.id,
        product.business_id,
        {"component_ids": component_ids},
    )
    db.commit()
    return {
        "product_id": product.id,
        "product_type": product.product_type,
        "components": payload.model_dump(mode="json")["components"],
    }


@api.get("/areas", tags=["tables"])
def list_areas(
    branch_id: int,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter", "branch_manager")),
    db: Session = Depends(get_db),
):
    branch_for_user(db, user, branch_id)
    return [
        serialize_area(item)
        for item in db.scalars(
            select(DiningArea).where(
                DiningArea.branch_id == branch_id,
                DiningArea.archived_at.is_(None),
            ).order_by(DiningArea.sort_order)
        )
    ]


@api.post("/areas", status_code=201, tags=["tables"])
async def create_area(
    payload: AreaCreate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "branch_manager")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, payload.branch_id)
    name = payload.name.strip()
    duplicate = db.scalar(
        select(DiningArea).where(
            DiningArea.branch_id == branch.id,
            DiningArea.archived_at.is_(None),
            func.lower(DiningArea.name) == name.lower(),
        )
    )
    if duplicate:
        raise HTTPException(status_code=409, detail="An area with this name already exists")
    area = DiningArea(
        business_id=branch.business_id,
        branch_id=branch.id,
        name=name,
        sort_order=payload.sort_order,
        columns=payload.columns,
        rows=payload.rows,
    )
    db.add(area)
    db.flush()
    audit(db, user, "area.created", "dining_area", area.id, branch.business_id, {"name": name})
    db.commit()
    db.refresh(area)
    result = serialize_area(area)
    await hub.broadcast(area.branch_id, "area.created", result)
    return result


@api.patch("/areas/{area_id}", tags=["tables"])
async def update_area(
    area_id: int,
    payload: AreaUpdate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "branch_manager")),
    db: Session = Depends(get_db),
):
    area = scoped_area_for_user(db, user, area_id, for_update=True)
    if not area or area.archived_at is not None:
        raise HTTPException(status_code=404, detail="Area not found")
    assert_version(area.version, payload.expected_version)
    changes = payload.model_dump(exclude_unset=True, exclude={"expected_version"})
    if "name" in changes:
        name = (changes["name"] or "").strip()
        if not name:
            raise HTTPException(status_code=422, detail="Area name is required")
        duplicate = db.scalar(
            select(DiningArea).where(
                DiningArea.branch_id == area.branch_id,
                DiningArea.id != area.id,
                DiningArea.archived_at.is_(None),
                func.lower(DiningArea.name) == name.lower(),
            )
        )
        if duplicate:
            raise HTTPException(status_code=409, detail="An area with this name already exists")
        changes["name"] = name
    for field in ("sort_order", "columns", "rows"):
        if field in changes and changes[field] is None:
            raise HTTPException(status_code=422, detail=f"Area {field} cannot be null")
    next_columns = changes.get("columns", area.columns)
    next_rows = changes.get("rows", area.rows)
    if next_columns != area.columns or next_rows != area.rows:
        tables = list(
            db.scalars(
                select(RestaurantTable).where(RestaurantTable.area_id == area.id, RestaurantTable.archived_at.is_(None))
            )
        )
        if any(
            not table_fits_dimensions(next_columns, next_rows, table.position_x, table.position_y)
            for table in tables
        ):
            raise CodedHTTPException(
                409,
                "Move the tables inside the new limits before reducing the area",
                "AREA_DIMENSIONS_CONTAIN_TABLES",
            )
    for key, value in changes.items():
        setattr(area, key, value)
    area.version += 1
    audit(db, user, "area.updated", "dining_area", area.id, area.business_id, changes)
    db.commit()
    db.refresh(area)
    result = serialize_area(area)
    await hub.broadcast(area.branch_id, "area.updated", result)
    return result


def archive_request_fingerprint(payload) -> str:
    body = payload.model_dump(mode="json")
    if "tables" in body:
        body["tables"] = sorted(body["tables"], key=lambda table: table["id"])
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def replay_archive(db, scope, key, business_id, payload):
    existing = get_idempotent_response(db, scope, key, business_id)
    if existing is None:
        return None
    if "_archive_request" in existing:
        if existing["_archive_request"] != archive_request_fingerprint(payload):
            raise CodedHTTPException(409, "This operation key was used with a different request", "ARCHIVE_IDEMPOTENCY_CONFLICT")
        return existing["_archive_response"]
    # Compatibility with successful empty-zone archives made before fingerprints.
    if isinstance(payload, AreaArchiveRequest) and not payload.include_tables and not payload.tables and payload.expected_version == existing.get("version", 0) - 1:
        return {**existing, "archived_table_ids": []}
    raise CodedHTTPException(409, "This operation key was used with a different request", "ARCHIVE_IDEMPOTENCY_CONFLICT")


def remember_archive(db, scope, key, business_id, payload, result):
    save_idempotent_response(db, scope, key, business_id, {
        "_archive_request": archive_request_fingerprint(payload),
        "_archive_response": result,
    })


@api.delete("/areas/{area_id}", tags=["tables"])
async def delete_area(
    area_id: int,
    payload: AreaArchiveRequest,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "branch_manager")),
    db: Session = Depends(get_db),
):
    key = (idempotency_key or "").strip()
    if not key:
        raise HTTPException(status_code=422, detail="Idempotency-Key header is required")
    area = scoped_area_for_user(db, user, area_id, for_update=True)
    if not area:
        raise HTTPException(status_code=404, detail="Area not found")
    scope = f"settings.area.{area.id}.archive"
    if (existing := replay_archive(db, scope, key, area.business_id, payload)) is not None:
        return existing
    if area.archived_at is not None:
        raise HTTPException(status_code=404, detail="Area not found")
    assert_version(area.version, payload.expected_version)
    tables = lock_rows(db, select(RestaurantTable).where(
        RestaurantTable.area_id == area.id,
        RestaurantTable.business_id == area.business_id,
        RestaurantTable.branch_id == area.branch_id,
        RestaurantTable.archived_at.is_(None),
    ).order_by(RestaurantTable.id), RestaurantTable)
    confirmed = {table.id: table.expected_version for table in payload.tables}
    if payload.include_tables:
        if set(confirmed) != {table.id for table in tables}:
            raise CodedHTTPException(409, "The tables in this area changed; review them again", "AREA_TABLES_CHANGED")
        for table in tables:
            assert_version(table.version, confirmed[table.id])
        ensure_tables_archivable(db, tables)
    elif tables:
        raise CodedHTTPException(409, "Confirm the tables before archiving this area", "AREA_HAS_ACTIVE_TABLES")
    for table in tables:
        before = table_archive_snapshot(table)
        table.archived_at = utcnow()
        table.version += 1
        audit(db, user, "table.archived", "table", table.id, table.business_id,
              {"before": before, "after": table_archive_snapshot(table)}, branch_id=table.branch_id)
    db.flush()
    before = serialize_area(area)
    archive_area(db, area)
    result = {**serialize_area(area), "archived_table_ids": [table.id for table in tables]}
    audit(db, user, "area.archived", "dining_area", area.id, area.business_id,
          {"before": before, "after": result}, branch_id=area.branch_id)
    remember_archive(db, scope, key, area.business_id, payload, result)
    db.commit()
    await hub.broadcast(area.branch_id, "area.archived", result)
    return result


@api.get("/tables", tags=["tables"])
def list_tables(
    branch_id: int,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter", "branch_manager")),
    db: Session = Depends(get_db),
):
    branch_for_user(db, user, branch_id)
    tables = list(db.scalars(select(RestaurantTable).where(RestaurantTable.branch_id == branch_id, active_table_clause())))
    active_order_by_table: dict[int, int] = {}
    active_orders = db.execute(
        select(Order.table_id, Order.id)
        .where(
            Order.branch_id == branch_id,
            Order.table_id.is_not(None),
            Order.status.not_in(["closed", "cancelled", "delivered"]),
            Order.table_released_at.is_(None),
        )
        .order_by(Order.created_at.desc())
    )
    for table_id, order_id in active_orders:
        if table_id is not None and table_id not in active_order_by_table:
            active_order_by_table[table_id] = order_id
    result = []
    for table in tables:
        serialized = serialize_table(table)
        active_order_id = active_order_by_table.get(table.id)
        serialized["active_order_id"] = active_order_id
        if active_order_id is not None and serialized["status"] in {"available", "reserved"}:
            serialized["status"] = "occupied"
        result.append(serialized)
    return result


@api.post("/tables", status_code=201, tags=["tables"])
def create_table(
    payload: TableCreate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "branch_manager")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, payload.branch_id)
    if payload.area_id is not None:
        area = scoped_area_for_user(db, user, payload.area_id, for_update=True)
        if not area or area.branch_id != branch.id or area.archived_at is not None:
            raise HTTPException(status_code=422, detail="Area does not belong to branch")
        if not table_fits_area(area, payload.position_x, payload.position_y):
            raise CodedHTTPException(
                422,
                "Table position is outside the area limits",
                "TABLE_OUTSIDE_AREA",
            )
    code = payload.code.strip().upper()
    name = payload.name.strip()
    duplicate = db.scalar(
        select(RestaurantTable).where(
            RestaurantTable.branch_id == branch.id,
            func.lower(RestaurantTable.code) == code.lower(),
        )
    )
    if duplicate:
        raise HTTPException(status_code=409, detail="A table with this code already exists")
    values = payload.model_dump(exclude={"code", "name"})
    table = RestaurantTable(
        business_id=branch.business_id,
        code=code,
        name=name,
        **values,
    )
    db.add(table)
    db.flush()
    audit(
        db,
        user,
        "table.created",
        "table",
        table.id,
        branch.business_id,
        {"name": table.name, "area_id": table.area_id, "capacity": table.capacity},
    )
    db.commit()
    db.refresh(table)
    return serialize_table(table)


@api.patch("/tables/{table_id}", tags=["tables"])
async def update_table(
    table_id: int,
    payload: TableUpdate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "branch_manager", "cashier", "waiter")),
    db: Session = Depends(get_db),
):
    preview = scoped_table_for_user(db, user, table_id)
    if not preview or preview.archived_at is not None:
        raise HTTPException(status_code=404, detail="Table not found")
    values = payload.model_dump(exclude_unset=True, exclude={"expected_version"})
    configuration_fields = {
        "area_id",
        "name",
        "capacity",
        "position_x",
        "position_y",
        "width",
        "height",
        "shape",
    }
    configuration_changes = configuration_fields.intersection(values)
    if configuration_changes and not user.has_role("superadmin", "owner", "manager", "branch_manager"):
        raise HTTPException(status_code=403, detail="Management role required for table configuration")
    if configuration_changes and payload.expected_version is None:
        raise HTTPException(status_code=422, detail="expected_version is required for table configuration")

    locked_areas: dict[int, DiningArea] = {}
    position_changes = {"area_id", "position_x", "position_y"}.intersection(values)
    if position_changes:
        area_ids = {area_id for area_id in (preview.area_id, values.get("area_id")) if area_id is not None}
        if area_ids:
            locked_areas = {
                area.id: area
                for area in lock_rows(db,
                    select(DiningArea)
                    .where(DiningArea.id.in_(area_ids), DiningArea.branch_id == preview.branch_id, DiningArea.archived_at.is_(None))
                    .order_by(DiningArea.id), DiningArea,
                )
            }

    table = scoped_table_for_user(db, user, table_id, for_update=True)
    if not table or table.archived_at is not None:
        raise HTTPException(status_code=404, detail="Table not found")
    ensure_tables_active(db, [table])
    assert_version(table.version, payload.expected_version)
    if "name" in values:
        name = (values["name"] or "").strip()
        if not name:
            raise HTTPException(status_code=422, detail="Table name is required")
        values["name"] = name
    target_area_id = values["area_id"] if "area_id" in values else table.area_id
    target_area = locked_areas.get(target_area_id) if target_area_id is not None else None
    if target_area_id is not None and position_changes and target_area is None:
        raise HTTPException(status_code=422, detail="Area does not belong to branch")
    if target_area is not None and position_changes:
        position_x = values.get("position_x", table.position_x)
        position_y = values.get("position_y", table.position_y)
        if not table_fits_area(target_area, position_x, position_y):
            raise CodedHTTPException(
                422,
                "Table position is outside the area limits",
                "TABLE_OUTSIDE_AREA",
            )
    if values.get("area_id") is not None and target_area is None:
        if not db.scalar(
            select(DiningArea.id).where(
                DiningArea.id == values["area_id"],
                DiningArea.branch_id == table.branch_id,
                DiningArea.archived_at.is_(None),
            )
        ):
            raise HTTPException(status_code=422, detail="Area does not belong to branch")
    for key, value in values.items():
        setattr(table, key, value)
    table.version += 1
    audit(db, user, "table.updated", "table", table.id, table.business_id, values)
    db.commit()
    result = serialize_table(table)
    await hub.broadcast(table.branch_id, "table.updated", result)
    return result


@api.delete("/tables/{table_id}", tags=["tables"])
async def delete_table(
    table_id: int,
    payload: ArchiveRequest,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "branch_manager")),
    db: Session = Depends(get_db),
):
    key = (idempotency_key or "").strip()
    if not key:
        raise HTTPException(status_code=422, detail="Idempotency-Key header is required")
    preview = scoped_table_for_user(db, user, table_id)
    if not preview:
        raise HTTPException(status_code=404, detail="Table not found")
    if preview.area_id is not None:
        scoped_area_for_user(db, user, preview.area_id, for_update=True)
    table = scoped_table_for_user(db, user, table_id, for_update=True)
    scope = f"settings.table.{table.id}.archive"
    if (existing := replay_archive(db, scope, key, table.business_id, payload)) is not None:
        return existing
    if table.archived_at is not None:
        raise HTTPException(status_code=404, detail="Table not found")
    assert_version(table.version, payload.expected_version)
    ensure_tables_archivable(db, [table])
    before = table_archive_snapshot(table)
    table.archived_at = utcnow()
    table.version += 1
    result = table_archive_snapshot(table)
    audit(db, user, "table.archived", "table", table.id, table.business_id,
          {"before": before, "after": result}, branch_id=table.branch_id)
    remember_archive(db, scope, key, table.business_id, payload, result)
    db.commit()
    await hub.broadcast(table.branch_id, "table.archived", result)
    return result


@api.get("/orders", tags=["orders"])
def list_orders(
    branch_id: int,
    status: str | None = None,
    channel: str | None = None,
    search: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter")),
    db: Session = Depends(get_db),
):
    branch_for_user(db, user, branch_id)
    statement = (
        select(Order)
        .where(Order.branch_id == branch_id, *order_access_filters(user))
        .options(selectinload(Order.items))
        .order_by(Order.created_at.desc())
        .limit(limit)
    )
    if status:
        statement = statement.where(Order.status == status)
    if channel:
        statement = statement.where(Order.channel == channel)
    if search:
        pattern = f"%{search.strip()}%"
        statement = statement.where(
            or_(
                Order.number.ilike(pattern),
                Order.folio == parse_order_folio(search) if parse_order_folio(search) is not None else False,
                Order.customer_name.ilike(pattern),
                Order.customer_phone.ilike(pattern),
            )
        )
    orders = list(db.scalars(statement))
    attach_recent_agent_order_changes(db, orders)
    return [serialize_pos_order(item) for item in orders]


@api.get("/orders/workspace", tags=["orders"])
def orders_workspace(
    branch_id: int,
    day: date | None = None,
    period: Literal["day", "all"] = "day",
    view: Literal["orders", "table_history"] = "orders",
    search: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter")),
    db: Session = Depends(get_db),
):
    branch = scoped_branch_for_user(db, user, branch_id)
    local_day = day or datetime.now(ZoneInfo("America/Lima")).date()
    local_start = datetime.combine(local_day, time.min, tzinfo=ZoneInfo("America/Lima"))
    start_utc = local_start.astimezone(timezone.utc)
    end_utc = (local_start + timedelta(days=1)).astimezone(timezone.utc)
    scope_conditions = [
        Order.business_id == branch.business_id,
        Order.branch_id == branch_id,
        *order_access_filters(user),
    ]
    if period == "day":
        scope_conditions.extend([
            Order.created_at >= start_utc,
            Order.created_at < end_utc,
        ])
    if view == "table_history":
        scope_conditions.extend([
            Order.channel == "dine_in",
            or_(
                Order.table_id.is_not(None),
                Order.table_released_at.is_not(None),
            ),
            or_(
                Order.status.in_(FINAL_TABLE_ORDER_STATUSES),
                Order.table_released_at.is_not(None),
            ),
        ])
    evidence_requires_review = (
        select(PaymentEvidence.id)
        .where(
            PaymentEvidence.order_id == Order.id,
            PaymentEvidence.business_id == Order.business_id,
            PaymentEvidence.status.in_(ORDER_REVIEW_EVIDENCE_STATUSES),
        )
        .exists()
    )
    review_count = db.scalar(
        select(func.count(Order.id)).where(
            *scope_conditions,
            or_(Order.status == "pending_confirmation", evidence_requires_review),
        )
    ) or 0

    filters = list(scope_conditions)
    if search and search.strip():
        pattern = f"%{search.strip()}%"
        filters.append(
            or_(
                Order.number.ilike(pattern),
                Order.folio == parse_order_folio(search) if parse_order_folio(search) is not None else False,
                Order.customer_name.ilike(pattern),
                Order.customer_phone.ilike(pattern),
            )
        )
    total = db.scalar(select(func.count(Order.id)).where(*filters)) or 0
    orders = list(
        db.scalars(
            select(Order)
            .where(*filters)
            .options(selectinload(Order.items))
            .order_by(Order.created_at.desc(), Order.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    )
    order_ids = [order.id for order in orders]
    evidence_order_ids = set(
        db.scalars(
            select(PaymentEvidence.order_id).where(
                PaymentEvidence.order_id.in_(order_ids),
                PaymentEvidence.business_id == branch.business_id,
                PaymentEvidence.status.in_(ORDER_REVIEW_EVIDENCE_STATUSES),
            )
        )
    ) if order_ids else set()
    paid_amounts = dict(db.execute(
        select(Payment.order_id, func.sum(Payment.amount))
        .where(
            Payment.order_id.in_(order_ids),
            Payment.business_id == branch.business_id,
            Payment.status == "confirmed",
        )
        .group_by(Payment.order_id)
    ).all()) if order_ids else {}
    refunded_amounts = dict(db.execute(select(CashMovement.order_id, func.sum(CashMovement.amount)).join(
        CashSession, CashSession.id == CashMovement.cash_session_id,
    ).where(
        CashMovement.order_id.in_(order_ids), CashMovement.movement_type == "refund",
        CashSession.business_id == branch.business_id, CashSession.branch_id == branch.id,
    ).group_by(CashMovement.order_id)).all()) if order_ids else {}
    attach_recent_agent_order_changes(db, orders)
    return {
        "day": local_day.isoformat(),
        "period": period,
        "view": view,
        "items": [
            serialize_order_summary(
                order,
                requires_review=(
                    order.status == "pending_confirmation" or order.id in evidence_order_ids
                ),
                paid_amount=paid_amounts.get(order.id, Decimal("0")),
                refunded_amount=refunded_amounts.get(order.id, Decimal("0")),
            )
            for order in orders
        ],
        "page": page,
        "page_size": page_size,
        "total": total,
        "review_count": review_count,
    }


@api.post("/orders", status_code=201, tags=["orders"])
async def create_order_endpoint(
    payload: OrderCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter")),
    db: Session = Depends(get_db),
):
    branch = scoped_branch_for_user(db, user, payload.branch_id)
    if user.has_role("waiter") and not user.has_role("owner", "superadmin", "manager", "cashier") and payload.channel != "dine_in":
        raise HTTPException(403, "Solo puedes crear pedidos de mesa.")
    scope = f"pos-order:{payload.branch_id}"
    existing = get_idempotent_response(db, scope, idempotency_key, branch.business_id)
    if existing:
        return existing
    payload = payload.model_copy(update={"source": "pos"})
    order = create_order(db, user, payload)
    db.flush()
    response = serialize_pos_order(order)
    save_idempotent_response(db, scope, idempotency_key, order.business_id, response)
    db.commit()
    response = serialize_pos_order(load_order(db, order.id))
    await hub.broadcast(order.branch_id, "order.created", response)
    return response


@api.get("/orders/{order_id}", tags=["orders"])
def get_order_endpoint(
    order_id: int,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter")),
    db: Session = Depends(get_db),
):
    order = scoped_order_for_user(db, user, order_id)
    attach_recent_agent_order_changes(db, [order])
    return serialize_pos_order(order)


@api.get("/orders/{order_id}/detail", tags=["orders"])
def get_order_detail(
    order_id: int,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter")),
    db: Session = Depends(get_db),
):
    order = scoped_order_for_user(db, user, order_id)
    attach_recent_agent_order_changes(db, [order])
    payments = list(
        db.scalars(
            select(Payment)
            .where(Payment.order_id == order.id, Payment.business_id == order.business_id)
            .order_by(Payment.received_at, Payment.id)
        )
    )
    evidence = list(
        db.scalars(
            select(PaymentEvidence)
            .where(PaymentEvidence.order_id == order.id, PaymentEvidence.business_id == order.business_id)
            .order_by(PaymentEvidence.created_at.desc(), PaymentEvidence.id.desc())
        )
    )
    tickets = list(
        db.scalars(
            select(KitchenTicket)
            .where(
                KitchenTicket.order_id == order.id,
                KitchenTicket.business_id == order.business_id,
                KitchenTicket.branch_id == order.branch_id,
            )
            .order_by(KitchenTicket.fired_at, KitchenTicket.station, KitchenTicket.sequence)
        )
    )
    paid_total = money(
        sum(
            (payment.amount for payment in payments if payment.status == "confirmed"),
            Decimal("0"),
        )
    )
    # A register rename must not change a receipt's historical identity.
    payment_ids = {str(payment.id) for payment in payments}
    register_names: dict[str, str] = {}
    payment_audits = db.scalars(select(AuditEvent).where(
        AuditEvent.business_id == order.business_id,
        or_(AuditEvent.branch_id == order.branch_id, AuditEvent.branch_id.is_(None)),
        AuditEvent.entity_type == "payment",
        AuditEvent.entity_id.in_(payment_ids),
        AuditEvent.action == "payment.created",
    ).order_by(AuditEvent.created_at, AuditEvent.id)) if payment_ids else []
    for event in payment_audits:
        snapshot = event.payload or {}
        name = snapshot.get("cash_register_name")
        if snapshot.get("order_id") == order.id and isinstance(name, str) and name.strip():
            register_names.setdefault(event.entity_id, name.strip())
    # Match the stored table ID; a later catalogue rename must not rewrite history.
    table_context = {"table_id": order.table_id, "table_name": None}
    for ticket in sorted(tickets, key=lambda item: (item.fired_at, item.id), reverse=True):
        context = ticket.context_snapshot or {}
        if context.get("table_id") is not None and (
            order.table_id is None or context["table_id"] == order.table_id
        ):
            table_context = {
                "table_id": context["table_id"],
                "table_name": context.get("table_name"),
                **{key: context[key] for key in ("area_id", "area_name") if key in context},
            }
            break
    checkout_context = checkout_receipt_context(db, order)
    if checkout_context is not None:
        table_context = {key: checkout_context.get(key) for key in ("table_id", "table_name", "area_id", "area_name")}
    cancellation = db.scalar(
        select(AuditEvent).where(
            AuditEvent.business_id == order.business_id,
            # Older audit records have no branch, but still identify this scoped order.
            or_(AuditEvent.branch_id == order.branch_id, AuditEvent.branch_id.is_(None)),
            AuditEvent.entity_type == "order",
            AuditEvent.entity_id == str(order.id),
            AuditEvent.action == "order.cancelled",
        ).order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc()).limit(1)
    ) if order.status == "cancelled" else None
    cancellation_reason = (cancellation.payload or {}).get("reason") if cancellation else None
    cancellation_reason = (cancellation_reason.strip() or None) if isinstance(cancellation_reason, str) else None
    refunds = order_refunds(db, order)
    return {
        "order": serialize_pos_order(order),
        "table_context": table_context,
        "cancellation_reason": cancellation_reason,
        "payments": [
            serialize_payment(payment, cash_register_name=register_names.get(str(payment.id)))
            for payment in payments
        ],
        "payment_summary": {
            "paid": float(paid_total),
            "remaining": float(max(money(order.total) - paid_total, Decimal("0"))),
        },
        "refunds": refunds,
        "financial_summary": financial_summary(order, paid_total, sum((cash_money(refund["amount"]) for refund in refunds), Decimal("0"))),
        "payment_evidence": [serialize_payment_evidence(item) for item in evidence],
        "payment_requests": [serialize_request(item) for item in requests_for_order(db, order)],
        "tickets": [serialize_ticket(ticket, order=order) for ticket in tickets],
        "edit_policy": order_edit_policy(db, order),
    }


@api.patch("/orders/{order_id}", tags=["orders"])
async def patch_order_endpoint(
    order_id: int,
    payload: OrderPatch,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter")),
    db: Session = Depends(get_db),
):
    order = scoped_order_for_user(db, user, order_id, for_update=True)
    values = payload.model_dump(exclude_unset=True, exclude={"expected_version", "expected_total"})
    if "channel" in values and not user.has_role("superadmin", "owner", "manager", "cashier"):
        raise HTTPException(403, "Solo puedes editar pedidos de mesa.")
    protected_edit = payload.expected_total is not None or "channel" in values
    if protected_edit:
        if not idempotency_key or payload.expected_version is None or payload.expected_total is None:
            raise HTTPException(status_code=422, detail="Idempotency-Key, expected_version y expected_total son obligatorios.")
        scope = f"order-details-edit:{order.id}"
        if existing := get_idempotent_response(db, scope, idempotency_key, order.business_id):
            return existing
        assert_version(order.version, payload.expected_version)
        changes = edit_order_details(db, order, values, payload.expected_total)
        order.version += 1
        audit(db, user, "order.updated", "order", order.id, order.business_id, changes, branch_id=order.branch_id)
        db.flush()
        result = serialize_pos_order(order)
        save_idempotent_response(db, scope, idempotency_key, order.business_id, result)
        db.commit()
        await hub.broadcast(order.branch_id, "order.updated", result)
        return result
    editable_statuses = {"draft", "pending_confirmation", "confirmed"}
    table_transfer_statuses = {"sent_to_kitchen", "preparing", "ready"}
    is_table_only_update = set(values) == {"table_id"}
    if order.status not in editable_statuses and not (
        order.status in table_transfer_statuses and is_table_only_update
    ):
        raise HTTPException(status_code=409, detail="Order can no longer be edited")
    assert_version(order.version, payload.expected_version)
    ensure_no_open_payment_evidence(db, order, "editing the order")
    audit_values = dict(values)
    changed_tables = (
        apply_order_table_assignment(db, order, values.pop("table_id"))
        if "table_id" in values
        else []
    )
    for key, value in values.items():
        if key == "discount":
            order.manual_discount = money(value)
        else:
            setattr(order, key, value)
    recalculate_order(db, order)
    order.version += 1
    audit(db, user, "order.updated", "order", order.id, order.business_id, audit_values)
    db.commit()
    result = serialize_pos_order(load_order(db, order.id))
    for table in changed_tables:
        await hub.broadcast(table.branch_id, "table.updated", serialize_table(table))
    await hub.broadcast(order.branch_id, "order.updated", result)
    return result


@api.post("/orders/{order_id}/items", status_code=201, tags=["orders"])
async def add_order_item_endpoint(
    order_id: int,
    payload: AddOrderItem,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter")),
    db: Session = Depends(get_db),
):
    order = scoped_order_for_user(db, user, order_id, for_update=True)
    assert_version(order.version, payload.expected_version)
    add_order_item(db, user, order, payload.item)
    db.commit()
    result = serialize_pos_order(load_order(db, order.id))
    await hub.broadcast(order.branch_id, "order.updated", result)
    return result


@api.post("/orders/{order_id}/item-batches", status_code=201, tags=["orders"])
async def add_order_item_batch_endpoint(
    order_id: int,
    payload: OrderItemBatch,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthContext = Depends(
        require_roles("superadmin", "owner", "manager", "cashier", "waiter")
    ),
    db: Session = Depends(get_db),
):
    if not idempotency_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key is required")
    order = scoped_order_for_user(db, user, order_id, for_update=True)
    scope = f"order-item-batch:{order.id}"
    existing = get_idempotent_response(db, scope, idempotency_key, order.business_id)
    if existing:
        return existing
    assert_version(order.version, payload.expected_version)
    new_items, tickets = append_order_item_batch(db, user, order, payload.items)
    db.flush()
    result = {
        "order": serialize_pos_order(order),
        "tickets": [serialize_ticket(ticket, order=order) for ticket in tickets],
        "appended_item_ids": [item.id for item in new_items],
    }
    save_idempotent_response(db, scope, idempotency_key, order.business_id, result)
    db.commit()
    result = {
        **result,
        "order": serialize_pos_order(scoped_order_for_user(db, user, order.id)),
    }
    await hub.broadcast(order.branch_id, "order.updated", result["order"])
    if tickets:
        await hub.broadcast(order.branch_id, "kitchen.ticket_created", result)
    return result


@api.post("/orders/{order_id}/item-revisions", status_code=201, tags=["orders"])
async def revise_order_items_endpoint(
    order_id: int,
    payload: OrderItemRevision,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthContext = Depends(
        require_roles("superadmin", "owner", "manager", "cashier", "waiter")
    ),
    db: Session = Depends(get_db),
):
    if not idempotency_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key is required")
    order = scoped_order_for_user(db, user, order_id, for_update=True)
    scope = f"order-item-revision:{order.id}"
    existing = get_idempotent_response(db, scope, idempotency_key, order.business_id)
    if existing:
        return existing
    assert_version(order.version, payload.expected_version)
    previous_ticket_ids = set(db.scalars(select(KitchenTicket.id).where(KitchenTicket.order_id == order.id)))
    replacements, cancellations, tickets = apply_order_item_revisions(
        db,
        user,
        order,
        payload.operations,
    )
    db.flush()
    result = {
        "order": serialize_pos_order(order),
        "tickets": [serialize_ticket(ticket, order=order) for ticket in tickets],
        "replacement_item_ids": [item.id for item in replacements],
        "cancelled_item_ids": [item.id for item in cancellations],
        "created_ticket_ids": [ticket.id for ticket in tickets if ticket.id not in previous_ticket_ids],
        "updated_ticket_ids": [ticket.id for ticket in tickets if ticket.id in previous_ticket_ids],
    }
    save_idempotent_response(db, scope, idempotency_key, order.business_id, result)
    db.commit()
    result = {
        **result,
        "order": serialize_pos_order(scoped_order_for_user(db, user, order.id)),
    }
    await hub.broadcast(order.branch_id, "order.updated", result["order"])
    if result["updated_ticket_ids"]:
        await hub.broadcast(order.branch_id, "kitchen.ticket_updated", result)
    if result["created_ticket_ids"]:
        await hub.broadcast(order.branch_id, "kitchen.ticket_created", result)
    return result


@api.delete("/orders/{order_id}/items/{item_id}", tags=["orders"])
async def remove_order_item_endpoint(
    order_id: int,
    item_id: int,
    expected_version: int | None = None,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter")),
    db: Session = Depends(get_db),
):
    order = scoped_order_for_user(db, user, order_id, for_update=True)
    ensure_branch_scope(user, order.business_id, order.branch_id)
    assert_version(order.version, expected_version)
    if order.status not in {"draft", "pending_confirmation", "confirmed"}:
        raise HTTPException(status_code=409, detail="Order can no longer be edited")
    ensure_no_open_payment_evidence(db, order, "removing products")
    item = next((candidate for candidate in order.items if candidate.id == item_id), None)
    if not item:
        raise HTTPException(status_code=404, detail="Order item not found")
    if not any(candidate.id != item_id for candidate in active_order_items(order)):
        raise CodedHTTPException(409, 'Para cancelar todos los productos, usa "Cancelar pedido" en el men\u00fa de tres puntos.', "ORDER_REQUIRES_CANCELLATION")
    db.delete(item)
    order.items.remove(item)
    recalculate_order(db, order)
    order.version += 1
    audit(db, user, "order.item_removed", "order", order.id, order.business_id, {"item_id": item_id})
    db.commit()
    result = serialize_pos_order(load_order(db, order.id))
    await hub.broadcast(order.branch_id, "order.updated", result)
    return result


@api.post("/orders/{order_id}/confirm", tags=["orders"])
async def confirm_order_endpoint(
    order_id: int,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter")),
    db: Session = Depends(get_db),
):
    order = scoped_order_for_user(db, user, order_id, for_update=True)
    scope = f"confirm-order:{order_id}"
    existing = get_idempotent_response(db, scope, idempotency_key, order.business_id)
    if existing:
        return existing
    ensure_no_open_payment_evidence(db, order, "confirming the order")
    confirm_order(db, user, order)
    db.flush()
    result = serialize_pos_order(order)
    save_idempotent_response(db, scope, idempotency_key, order.business_id, result)
    db.commit()
    result = serialize_pos_order(load_order(db, order.id))
    await hub.broadcast(order.branch_id, "order.updated", result)
    return result


@api.post("/orders/{order_id}/confirm-and-send", tags=["orders"])
async def confirm_and_send_order_endpoint(
    order_id: int,
    payload: OrderCommand,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthContext = Depends(
        require_roles("superadmin", "owner", "manager", "cashier", "waiter")
    ),
    db: Session = Depends(get_db),
):
    if not idempotency_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key is required")
    order = scoped_order_for_user(db, user, order_id, for_update=True)
    scope = f"confirm-send-order:{order.id}"
    existing = get_idempotent_response(db, scope, idempotency_key, order.business_id)
    if existing:
        return existing
    assert_version(order.version, payload.expected_version)
    if order.status in {"draft", "pending_confirmation"}:
        confirm_order(db, user, order)
    tickets = send_order_to_kitchen(db, user, order)
    db.flush()
    result = {
        "order": serialize_pos_order(order),
        "tickets": [serialize_ticket(ticket, order=order) for ticket in tickets],
    }
    save_idempotent_response(db, scope, idempotency_key, order.business_id, result)
    db.commit()
    result = {
        **result,
        "order": serialize_pos_order(scoped_order_for_user(db, user, order.id)),
    }
    await hub.broadcast(order.branch_id, "order.updated", result["order"])
    await hub.broadcast(order.branch_id, "kitchen.ticket_created", result)
    return result


@api.post("/orders/{order_id}/send-to-kitchen", tags=["orders"])
async def send_to_kitchen_endpoint(
    order_id: int,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter")),
    db: Session = Depends(get_db),
):
    order = scoped_order_for_user(db, user, order_id, for_update=True)
    scope = f"send-kitchen:{order_id}"
    existing = get_idempotent_response(db, scope, idempotency_key, order.business_id)
    if existing:
        return existing
    tickets = send_order_to_kitchen(db, user, order)
    db.flush()
    result = {"order": serialize_pos_order(order), "tickets": [serialize_ticket(ticket, order=order) for ticket in tickets]}
    save_idempotent_response(db, scope, idempotency_key, order.business_id, result)
    db.commit()
    await hub.broadcast(order.branch_id, "kitchen.ticket_created", result)
    return result


@api.post("/orders/{order_id}/transition", tags=["orders"])
async def transition_order_endpoint(
    order_id: int,
    payload: OrderTransition,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter", "dispatcher")),
    db: Session = Depends(get_db),
):
    order = scoped_order_for_user(db, user, order_id, for_update=True)
    assert_version(order.version, payload.expected_version)
    previous_status = order.status
    transition_order(db, user, order, payload.status, reason=payload.reason,
        delivery_collection=payload.delivery_collection, expected_version=payload.expected_version)
    if order.status != previous_status and order.status == "ready":
        ready_event(db, order)
    elif order.status != previous_status and order.status in {"dispatched", "delivered", "cancelled"}:
        create_integration_event(
            db,
            order,
            f"order.{order.status}",
            {"status": order.status},
        )
    db.commit()
    result = serialize_pos_order(load_order(db, order.id))
    await hub.broadcast(order.branch_id, "order.updated", result)
    return result


@api.get("/orders/{order_id}/cancellation-preview", tags=["orders"])
def preview_order_cancellation(
    order_id: int,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter", "dispatcher")),
    db: Session = Depends(get_db),
):
    order = scoped_order_for_user(db, user, order_id)
    collected = db.scalar(select(func.coalesce(func.sum(Payment.amount), 0)).where(
        Payment.order_id == order.id, Payment.business_id == order.business_id, Payment.status == "confirmed",
    ))
    refunds = order_refunds(db, order)
    summary = financial_summary(order, collected, sum((cash_money(item["amount"]) for item in refunds), Decimal("0")))
    can_refund = user.has_role("superadmin", "owner", "manager", "cashier")
    allowed = "cancelled" in ORDER_TRANSITIONS.get(order.status, set())
    reason = None if allowed else "Este pedido ya no admite cancelación."
    evidence = db.scalar(select(PaymentEvidence.id).where(
        PaymentEvidence.order_id == order.id, PaymentEvidence.business_id == order.business_id,
        PaymentEvidence.status.in_(ORDER_REVIEW_EVIDENCE_STATUSES),
    ).limit(1))
    if evidence is not None:
        allowed, reason = False, "Resuelve la revisión del comprobante antes de cancelar el pedido."
    if summary["refundable"] > 0 and not can_refund:
        allowed, reason = False, "Un cajero o encargado debe registrar la cancelación y el reembolso."
    rows = db.execute(select(CashRegister, CashSession).outerjoin(CashSession, and_(
        CashSession.register_id == CashRegister.id, CashSession.status == "open",
    )).where(
        CashRegister.business_id == order.business_id, CashRegister.branch_id == order.branch_id,
        CashRegister.id.in_(user.cash_register_ids) if user.cash_register_ids is not None else True,
        CashRegister.active.is_(True), CashRegister.archived_at.is_(None),
    ).order_by(CashRegister.id)).all() if can_refund else []
    return {"order_id": order.id, "branch_id": order.branch_id, "order_version": order.version,
        "can_cancel": allowed, "reason": reason, "can_refund": can_refund,
        "refundable_amount": summary["refundable"], "financial_summary": summary,
        "refund_methods": list(REFUND_METHODS), "registers": [{"id": register.id, "name": register.name,
            "version": register.version, "session_id": session.id if session else None,
            "session_version": session.version if session else 0} for register, session in rows]}


@api.post("/orders/{order_id}/cancel", tags=["orders"])
async def cancel_order_and_refund(
    order_id: int,
    payload: OrderCancel,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter", "dispatcher")),
    db: Session = Depends(get_db),
):
    if not idempotency_key or not idempotency_key.strip():
        raise HTTPException(status_code=422, detail="Idempotency-Key is required")
    order = scoped_order_for_user(db, user, order_id, for_update=True)
    scope, digest = f"order-cancel-refund:{order.id}", cash_request_digest(payload)
    if (existing := replay_cash_request(db, scope, idempotency_key, order.business_id, digest)) is not None:
        return existing
    assert_version(order.version, payload.expected_version)
    if "cancelled" not in ORDER_TRANSITIONS.get(order.status, set()):
        raise CodedHTTPException(409, "Order can no longer be cancelled", "ORDER_CANCELLATION_UNAVAILABLE")
    ensure_no_open_payment_evidence(db, order, "cancelling the order")
    collected = cash_money(db.scalar(select(func.coalesce(func.sum(Payment.amount), 0)).where(
        Payment.order_id == order.id, Payment.business_id == order.business_id, Payment.status == "confirmed",
    )))
    prior_refunded = cash_money(sum((cash_money(row["amount"]) for row in order_refunds(db, order)), Decimal("0")))
    refundable = max(collected - prior_refunded, Decimal("0"))
    refund_total = sum((cash_money(row.amount) for row in payload.refunds), Decimal("0"))
    if refund_total != refundable:
        raise CodedHTTPException(422, "Refunds must equal the net amount actually collected", "ORDER_REFUND_AMOUNT_MISMATCH")
    session, register = None, None
    if refundable > 0:
        if not user.has_role("superadmin", "owner", "manager", "cashier"):
            raise CodedHTTPException(403, "This role cannot record refunds", "ORDER_REFUND_FORBIDDEN")
        if not payload.refund_confirmed:
            raise CodedHTTPException(422, "Confirm that the refund was actually made", "ORDER_REFUND_CONFIRMATION_REQUIRED")
        if payload.register_id is None or payload.expected_cash_version is None or "expected_session_id" not in payload.model_fields_set:
            raise CodedHTTPException(422, "Select an active register and its confirmed cash period", "ORDER_REFUND_CASH_PERIOD_REQUIRED")
        scoped_cash_register(db, user, payload.register_id)
        register = lock_cash_register(db, business_id=order.business_id, branch_id=order.branch_id, register_id=payload.register_id)
        session = db.scalar(select(CashSession).where(
            CashSession.register_id == register.id, CashSession.status == "open",
        ).with_for_update().execution_options(populate_existing=True))
        assert_cash_period(session, payload.expected_session_id, provided=True)
        if payload.expected_cash_version != (session.version if session else 0):
            raise CodedHTTPException(409, "Cash period changed on another terminal", "CASH_CUT_STALE")
        if session is None:
            session, _ = open_or_get_cash_session(db, register, actor_id=user.user_id)
    elif payload.refunds or payload.refund_confirmed:
        raise CodedHTTPException(422, "This order has no collected amount to refund", "ORDER_REFUND_NOT_APPLICABLE")

    # Keep the established kitchen, inventory, occupied-table and print cleanup.
    # This endpoint adds only an atomic ledger entry, never changes old payments.
    transition_order(db, user, order, "cancelled", reason=payload.reason)
    display_name = actor_display_name(db, user, business_id=order.business_id, branch_id=order.branch_id)
    if session is not None:
        original_methods = sorted(set(db.scalars(select(Payment.method).join(Order, Order.id == Payment.order_id).where(
            Payment.order_id == order.id, Payment.business_id == order.business_id,
            Payment.status == "confirmed", Order.business_id == order.business_id, Order.branch_id == order.branch_id,
        ))))
        for item in sorted(payload.refunds, key=lambda row: row.method):
            movement = CashMovement(cash_session_id=session.id, order_id=order.id,
                movement_type="refund", payment_method=item.method, amount=cash_money(item.amount),
                reference_type="order", reference_id=str(order.id), note=payload.reason, created_by=user.user_id)
            db.add(movement)
            db.flush()
            audit(db, user, "cash.refund_created", "cash_movement", movement.id, order.business_id,
                {**cash_audit_snapshot(movement, session, register), "order": order_identity_snapshot(order),
                 "original_payment_methods": original_methods}, branch_id=order.branch_id, actor_display_name=display_name)
        session.version += 1
    create_integration_event(db, order, "order.cancelled", {"status": order.status})
    db.flush()
    refunds = order_refunds(db, order)
    result = {"order": serialize_pos_order(order), "refunds": refunds,
        "financial_summary": financial_summary(order, collected, prior_refunded + refund_total),
        "cash_period": {"register_id": register.id, "session_id": session.id, "version": session.version} if session else None}
    save_cash_request(db, scope, idempotency_key, order.business_id, digest, result)
    db.commit()
    await hub.broadcast(order.branch_id, "order.updated", result["order"])
    return result


@api.post("/orders/{order_id}/payments", status_code=201, tags=["payments"])
async def create_payment_endpoint(
    order_id: int,
    payload: PaymentCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier")),
    db: Session = Depends(get_db),
):
    order = scoped_order_for_user(db, user, order_id, for_update=True)
    if user.cash_register_ids is not None or order.checkout_register_id is not None:
        payment_register_scope(db, user, order, payload.cash_session_id, payload.register_id)
    if payload.payment_request_id:
        from .agent_checkout_api import replay, finish
        from .agent_delivery_payments import settle_delivery_payment
        scope = f"delivery-payment-settle:{order.id}:{payload.payment_request_id}"
        previous, digest = replay(db, order, scope, idempotency_key, payload)
        if previous is not None:
            return previous
        ensure_no_open_payment_evidence(db, order, "recording another payment")
        payment = settle_delivery_payment(db, user, order, payload)
        result = {"payment": {"id": payment.id, "order_id": payment.order_id,
            "cash_session_id": payment.cash_session_id, "method": payment.method,
            "amount": float(payment.amount), "status": payment.status}, "order": serialize_pos_order(order)}
        return await finish(db, order, scope, idempotency_key, digest, result)
    scope = f"order-payment:{order_id}"
    existing = get_idempotent_response(db, scope, idempotency_key, order.business_id)
    if existing:
        return existing
    assert_version(order.version, payload.expected_version)
    ensure_no_open_payment_evidence(db, order, "recording another payment")
    payment = add_payment(db, user, order, payload)
    db.flush()
    result = {
        "payment": {
            "id": payment.id,
            "order_id": payment.order_id,
            "cash_session_id": payment.cash_session_id,
            "method": payment.method,
            "amount": float(payment.amount),
            "status": payment.status,
        },
        "order": serialize_pos_order(order),
    }
    save_idempotent_response(db, scope, idempotency_key, order.business_id, result)
    db.commit()
    await hub.broadcast(order.branch_id, "payment.created", result)
    return result


require_table_collection = require_roles("superadmin", "owner", "manager", "cashier")


@api.post("/orders/{order_id}/table-checkout/start", tags=["tables"])
async def start_table_checkout_endpoint(
    order_id: int,
    payload: TableCheckoutStart,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthContext = Depends(
        require_roles("superadmin", "owner", "manager", "cashier", "waiter")
    ),
    db: Session = Depends(get_db),
):
    if not idempotency_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key is required")
    order = scoped_order_for_user(db, user, order_id, for_update=True)
    register_id = getattr(payload, "register_id", None)
    defer_register = getattr(payload, "defer_register", False)
    if defer_register:
        require_table_collection(user)
    checkout_register(db, user, order, register_id, allow_deferred=defer_register)
    scope = f"table-checkout-start:{order.id}"
    existing = get_idempotent_response(db, scope, idempotency_key, order.business_id)
    if existing:
        return existing
    assert_version(order.version, payload.expected_version)
    start_table_checkout(db, user, order, register_id=register_id, defer_register=defer_register)
    db.flush()
    result = {"order": serialize_pos_order(order)}
    save_idempotent_response(db, scope, idempotency_key, order.business_id, result)
    db.commit()
    result = {"order": serialize_pos_order(scoped_order_for_user(db, user, order.id))}
    await hub.broadcast(order.branch_id, "order.updated", result["order"])
    return result


@api.post("/orders/{order_id}/table-checkout/reopen", tags=["tables"])
async def reopen_table_checkout_endpoint(
    order_id: int,
    payload: OrderCommand,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthContext = Depends(
        require_roles("superadmin", "owner", "manager", "cashier", "waiter")
    ),
    db: Session = Depends(get_db),
):
    if not idempotency_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key is required")
    order = scoped_order_for_user(db, user, order_id, for_update=True)
    if order.checkout_register_id is not None:
        checkout_register(db, user, order, order.checkout_register_id)
    scope = f"table-checkout-reopen:{order.id}"
    existing = get_idempotent_response(db, scope, idempotency_key, order.business_id)
    if existing:
        return existing
    assert_version(order.version, payload.expected_version)
    reopen_table_checkout(db, user, order)
    db.flush()
    result = {"order": serialize_pos_order(order)}
    save_idempotent_response(db, scope, idempotency_key, order.business_id, result)
    db.commit()
    result = {"order": serialize_pos_order(scoped_order_for_user(db, user, order.id))}
    await hub.broadcast(order.branch_id, "order.updated", result["order"])
    return result


@api.post("/orders/{order_id}/table-checkout/pay", tags=["tables", "payments"])
async def pay_table_checkout_endpoint(
    order_id: int,
    payload: TableCheckoutPayment,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthContext = Depends(require_table_collection),
    db: Session = Depends(get_db),
):
    if not idempotency_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key is required")
    order = scoped_order_for_user(db, user, order_id, for_update=True)
    if not payload.payments:
        checkout_register(db, user, order, order.checkout_register_id, allow_deferred=True)
    elif user.cash_register_ids is not None or order.checkout_register_id is not None:
        for payment in payload.payments:
            payment_register_scope(db, user, order, payment.cash_session_id, payment.register_id)
    scope = f"table-checkout-pay:{order.id}"
    existing = get_idempotent_response(db, scope, idempotency_key, order.business_id)
    if existing:
        return existing
    assert_version(order.version, payload.expected_version)
    payments = pay_table_checkout(db, user, order, payload.payments)
    db.flush()
    table = db.get(RestaurantTable, order.table_id) if order.table_id else None
    result = {
        "order": serialize_pos_order(order),
        "payments": [serialize_payment(payment) for payment in payments],
        "table": serialize_table(table) if table else None,
    }
    save_idempotent_response(db, scope, idempotency_key, order.business_id, result)
    db.commit()
    result["order"] = serialize_pos_order(scoped_order_for_user(db, user, order.id))
    if payments:
        await hub.broadcast(order.branch_id, "payment.created", result)
    await hub.broadcast(order.branch_id, "order.updated", result["order"])
    if result["table"]:
        await hub.broadcast(order.branch_id, "table.updated", result["table"])
    return result


@api.post("/orders/{order_id}/split-preview", tags=["payments"])
def split_order_preview(
    order_id: int,
    payload: SplitPreview,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter")),
    db: Session = Depends(get_db),
):
    order = scoped_order_for_user(db, user, order_id)
    paid = money(
        db.scalar(select(func.coalesce(func.sum(Payment.amount), 0)).where(Payment.order_id == order.id, Payment.status == "confirmed"))
    )
    remaining = max(money(order.total) - paid, Decimal("0"))
    return {"remaining": float(remaining), "parts": [float(value) for value in split_amounts(remaining, payload.parts)]}


def kitchen_read_filters(user: AuthContext):
    if user.has_role("kitchen"):
        return []
    filters = order_access_filters(user)
    if not filters:
        return []
    visible_orders = select(Order.id).where(*filters).correlate(None)
    return [KitchenTicket.order_id.in_(visible_orders)]


@api.get("/kitchen/commands", tags=["kitchen"])
def list_kitchen_commands(
    branch_id: int,
    view: str = Query(default="active", pattern="^(active|history)$"),
    local_date: date | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=12, ge=1, le=100),
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter", "kitchen")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, branch_id)
    base_filters = (
        KitchenTicket.business_id == branch.business_id,
        KitchenTicket.branch_id == branch.id,
        *kitchen_read_filters(user),
    )
    status_filter = (
        KitchenTicket.status.in_(["queued", "preparing"])
        if view == "active"
        else KitchenTicket.status.in_(["ready", "served"])
    )
    filters = [*base_filters, status_filter]
    if view == "history":
        lima = ZoneInfo("America/Lima")
        selected_date = local_date or datetime.now(lima).date()
        start_at = datetime.combine(selected_date, time.min, tzinfo=lima).astimezone(timezone.utc)
        end_at = start_at + timedelta(days=1)
        filters.extend(
            [
                KitchenTicket.ready_at.is_not(None),
                KitchenTicket.ready_at >= start_at,
                KitchenTicket.ready_at < end_at,
            ]
        )

    total = db.scalar(
        select(func.count(KitchenTicket.id)).where(*filters)
    ) or 0
    active_count = db.scalar(
        select(func.count(KitchenTicket.id)).where(
            *base_filters,
            KitchenTicket.status.in_(["queued", "preparing"]),
        )
    ) or 0
    order_by = (
        (KitchenTicket.fired_at.asc(), KitchenTicket.id.asc())
        if view == "active"
        else (KitchenTicket.ready_at.desc(), KitchenTicket.id.desc())
    )
    statement = (
        select(KitchenTicket, Order, RestaurantTable.name.label("table_name"))
        .join(
            Order,
            and_(
                Order.id == KitchenTicket.order_id,
                Order.business_id == KitchenTicket.business_id,
                Order.branch_id == KitchenTicket.branch_id,
            ),
        )
        .outerjoin(
            RestaurantTable,
            and_(
                RestaurantTable.id == Order.table_id,
                RestaurantTable.business_id == KitchenTicket.business_id,
                RestaurantTable.branch_id == KitchenTicket.branch_id,
            ),
        )
        .where(*filters)
        .order_by(*order_by)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    rows = db.execute(statement).all()
    actors = {(ticket.context_snapshot or {}).get("created_by") or order.created_by for ticket, order, _ in rows}
    names = kitchen_author_names(db, branch.business_id, branch.id, actors - {None})
    items = [
        serialize_ticket(ticket, order=order, table_name=table_name,
                         created_by_name=names.get((ticket.context_snapshot or {}).get("created_by") or order.created_by))
        for ticket, order, table_name in rows
    ]
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "active_count": active_count,
        "view": view,
    }


def _kitchen_command_statement(user: AuthContext, command_id: int):
    statement = select(KitchenTicket).where(KitchenTicket.id == command_id)
    if not user.is_superadmin:
        statement = statement.where(KitchenTicket.business_id == user.business_id)
        if user.branch_id is not None:
            statement = statement.where(KitchenTicket.branch_id == user.branch_id)
        elif user.branch_ids is not None:
            statement = statement.where(KitchenTicket.branch_id.in_(user.branch_ids))
    return statement


def serialize_scoped_command(db: Session, ticket: KitchenTicket, order: Order) -> dict:
    actor = (ticket.context_snapshot or {}).get("created_by") or order.created_by
    names = kitchen_author_names(db, ticket.business_id, ticket.branch_id, {actor} if actor else set())
    return serialize_ticket(ticket, order=order, created_by_name=names.get(actor))


@api.post("/kitchen/commands/{command_id}/complete", tags=["kitchen"])
async def complete_kitchen_command_endpoint(
    command_id: int,
    payload: KitchenCommandAction,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthContext = Depends(
        require_roles("superadmin", "owner", "manager", "kitchen")
    ),
    db: Session = Depends(get_db),
):
    if not idempotency_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key is required")
    statement = _kitchen_command_statement(user, command_id)
    candidate = db.scalar(statement)
    if not candidate:
        raise HTTPException(status_code=404, detail="Kitchen command not found")
    scope = f"kitchen-command-complete:{candidate.id}"
    existing = get_idempotent_response(db, scope, idempotency_key, candidate.business_id)
    if existing:
        return kitchen_action_response(user, existing)
    order = scoped_order_for_user(db, user, candidate.order_id, for_update=True, kitchen=True)
    ticket = db.scalar(statement.with_for_update().execution_options(populate_existing=True))
    if not ticket:
        raise HTTPException(status_code=404, detail="Kitchen command not found")
    previous_order_status = order.status
    complete_kitchen_command(db, user, order, ticket, payload.expected_status, payload.expected_version)
    if previous_order_status != "ready" and order.status in {"ready", "closed"}:
        ready_event(db, order)
    db.flush()
    result = {
        "command": serialize_scoped_command(db, ticket, order),
        "order": serialize_pos_order(order),
    }
    save_idempotent_response(db, scope, idempotency_key, ticket.business_id, result)
    db.commit()
    await hub.broadcast(ticket.branch_id, "kitchen.ticket_updated", result)
    await hub.broadcast(ticket.branch_id, "order.updated", result["order"])
    return kitchen_action_response(user, result)


@api.post("/kitchen/commands/{command_id}/reopen", tags=["kitchen"])
async def reopen_kitchen_command_endpoint(
    command_id: int,
    payload: KitchenCommandAction,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthContext = Depends(
        require_roles("superadmin", "owner", "manager", "kitchen")
    ),
    db: Session = Depends(get_db),
):
    if not idempotency_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key is required")
    statement = _kitchen_command_statement(user, command_id)
    candidate = db.scalar(statement)
    if not candidate:
        raise HTTPException(status_code=404, detail="Kitchen command not found")
    scope = f"kitchen-command-reopen:{candidate.id}"
    existing = get_idempotent_response(db, scope, idempotency_key, candidate.business_id)
    if existing:
        return kitchen_action_response(user, existing)
    order = scoped_order_for_user(db, user, candidate.order_id, for_update=True, kitchen=True)
    ticket = db.scalar(statement.with_for_update().execution_options(populate_existing=True))
    if not ticket:
        raise HTTPException(status_code=404, detail="Kitchen command not found")
    reopen_kitchen_command(db, user, order, ticket, payload.expected_status, payload.expected_version)
    db.flush()
    result = {
        "command": serialize_scoped_command(db, ticket, order),
        "order": serialize_pos_order(order),
    }
    save_idempotent_response(db, scope, idempotency_key, ticket.business_id, result)
    db.commit()
    await hub.broadcast(ticket.branch_id, "kitchen.ticket_updated", result)
    await hub.broadcast(ticket.branch_id, "order.updated", result["order"])
    return kitchen_action_response(user, result)


@api.get("/kitchen/tickets", tags=["kitchen"])
def list_kitchen_tickets(
    branch_id: int,
    status: str | None = None,
    station: str | None = None,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter", "kitchen")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, branch_id)
    statement = (
        select(KitchenTicket, Order, RestaurantTable.name.label("table_name"))
        .outerjoin(
            Order,
            and_(
                Order.id == KitchenTicket.order_id,
                Order.business_id == KitchenTicket.business_id,
                Order.branch_id == KitchenTicket.branch_id,
            ),
        )
        .outerjoin(
            RestaurantTable,
            and_(
                RestaurantTable.id == Order.table_id,
                RestaurantTable.business_id == KitchenTicket.business_id,
                RestaurantTable.branch_id == KitchenTicket.branch_id,
            ),
        )
        .where(
            KitchenTicket.business_id == branch.business_id,
            KitchenTicket.branch_id == branch.id,
            *kitchen_read_filters(user),
        )
        .order_by(KitchenTicket.fired_at.asc())
    )
    if status:
        statement = statement.where(KitchenTicket.status == status)
    else:
        statement = statement.where(KitchenTicket.status.in_(["queued", "preparing", "ready"]))
    if station:
        statement = statement.where(KitchenTicket.station == station)
    return [
        serialize_ticket(ticket, order=order, table_name=table_name)
        for ticket, order, table_name in db.execute(statement).all()
    ]


@api.post("/kitchen/tickets/{ticket_id}/transition", tags=["kitchen"])
async def transition_ticket(
    ticket_id: int,
    payload: TicketTransition,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "kitchen")),
    db: Session = Depends(get_db),
):
    statement = select(KitchenTicket).where(KitchenTicket.id == ticket_id)
    if not user.is_superadmin:
        statement = statement.where(KitchenTicket.business_id == user.business_id)
        if user.branch_id is not None:
            statement = statement.where(KitchenTicket.branch_id == user.branch_id)
        elif user.branch_ids is not None:
            statement = statement.where(KitchenTicket.branch_id.in_(user.branch_ids))
    ticket = db.scalar(statement)
    if not ticket:
        raise HTTPException(status_code=404, detail="Kitchen ticket not found")
    order = scoped_order_for_user(db, user, ticket.order_id, for_update=True, kitchen=True)
    ticket = db.scalar(statement.with_for_update().execution_options(populate_existing=True))
    if not ticket:
        raise HTTPException(status_code=404, detail="Kitchen ticket not found")
    if order.status == "cancelled":
        raise CodedHTTPException(
            409,
            "Kitchen tickets cannot change after the order is cancelled",
            "ORDER_CANCELLED",
        )
    if payload.expected_status != ticket.status:
        raise CodedHTTPException(
            409,
            "Kitchen ticket changed on another terminal",
            "KITCHEN_TICKET_STALE",
        )
    assert_command_version(ticket, payload.expected_version)
    allowed = {
        "queued": {"preparing", "cancelled"},
        "preparing": {"ready", "cancelled"},
        "ready": {"served"},
    }
    if payload.status != ticket.status and payload.status not in allowed.get(ticket.status, set()):
        raise HTTPException(status_code=409, detail="Invalid kitchen transition")
    if ticket.status != payload.status:
        ticket.version += 1
    ticket.status = payload.status
    if payload.status == "preparing":
        ticket.started_at = utcnow()
    if payload.status == "ready":
        ticket.ready_at = utcnow()
    sibling_statuses = list(
        db.scalars(select(KitchenTicket.status).where(KitchenTicket.order_id == order.id, KitchenTicket.id != ticket.id))
    ) + [payload.status]
    previous_order_status = order.status
    if sibling_statuses and all(value in {"ready", "served"} for value in sibling_statuses):
        if order.table_released_at is not None:
            order.status = "closed"
            order.closed_at = order.closed_at or utcnow()
        else:
            order.status = "ready"
    elif any(value == "preparing" for value in sibling_statuses):
        order.status = "preparing"
    order.version += 1
    if previous_order_status != "ready" and order.status in {"ready", "closed"}:
        ready_event(db, order)
    audit(db, user, f"kitchen.{payload.status}", "kitchen_ticket", ticket.id, ticket.business_id)
    db.commit()
    result = serialize_ticket(ticket, order=order)
    await hub.broadcast(ticket.branch_id, "kitchen.ticket_updated", result)
    return result


@api.post("/kitchen/tickets/{ticket_id}/print", tags=["kitchen"])
def register_ticket_print(
    ticket_id: int,
    user: AuthContext = Depends(
        require_roles("superadmin", "owner", "manager", "kitchen", "cashier", "waiter")
    ),
    db: Session = Depends(get_db),
):
    ticket = db.scalar(select(KitchenTicket).where(KitchenTicket.id == ticket_id, *kitchen_read_filters(user)))
    if not ticket:
        raise HTTPException(status_code=404, detail="Kitchen ticket not found")
    branch_for_user(db, user, ticket.branch_id)
    ticket.print_count += 1
    db.commit()
    return serialize_ticket(ticket, order=db.get(Order, ticket.order_id))


@api.get("/cash/registers", tags=["cash"])
def list_registers(
    branch_id: int,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter")),
    db: Session = Depends(get_db),
):
    branch_for_user(db, user, branch_id)
    return [
        (serialize_cash_register(db, item) if user.has_role("superadmin", "owner", "manager", "cashier")
         else {"id": item.id, "branch_id": item.branch_id, "name": item.name, "active": item.active})
        for item in db.scalars(
            select(CashRegister).where(
                CashRegister.branch_id == branch_id,
                CashRegister.id.in_(user.cash_register_ids) if user.cash_register_ids is not None else True,
                CashRegister.active.is_(True),
                CashRegister.archived_at.is_(None),
            ).order_by(CashRegister.is_default.desc(), CashRegister.name, CashRegister.id)
        )
    ]


@api.post("/cash/registers", status_code=201, tags=["cash"])
def create_register(
    payload: RegisterCreate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, payload.branch_id)
    active_count = db.scalar(
        select(func.count(CashRegister.id)).where(
            CashRegister.branch_id == branch.id,
            CashRegister.active.is_(True),
            CashRegister.archived_at.is_(None),
        )
    ) or 0
    make_default = payload.is_default or active_count == 0
    if make_default:
        for existing in db.scalars(
            select(CashRegister).where(
                CashRegister.branch_id == branch.id,
                CashRegister.is_default.is_(True),
            ).with_for_update()
        ):
            existing.is_default = False
            existing.version += 1
        db.flush()
    register = CashRegister(
        business_id=branch.business_id,
        branch_id=branch.id,
        name=payload.name.strip(),
        is_default=make_default,
    )
    db.add(register)
    db.commit()
    db.refresh(register)
    return serialize_cash_register(db, register)


@api.patch("/cash/registers/{register_id}", tags=["cash"])
def update_register_settings(
    register_id: int,
    payload: RegisterSettingsUpdate,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager")),
    db: Session = Depends(get_db),
):
    key = (idempotency_key or "").strip()
    if not key:
        raise HTTPException(status_code=422, detail="Idempotency-Key header is required")
    candidate = scoped_cash_register(db, user, register_id)
    register = db.scalar(
        select(CashRegister).where(CashRegister.id == candidate.id).with_for_update()
    )
    scope = f"settings.cash_register.{register.id}.update"
    if existing := get_idempotent_response(db, scope, key, register.business_id):
        return existing
    assert_version(register.version, payload.expected_version)
    changes = payload.model_dump(exclude={"expected_version"}, exclude_none=True)
    if "name" in changes:
        changes["name"] = changes["name"].strip()
    if changes.get("is_default"):
        for item in db.scalars(
            select(CashRegister).where(
                CashRegister.branch_id == register.branch_id,
                CashRegister.id != register.id,
                CashRegister.is_default.is_(True),
            ).with_for_update()
        ):
            item.is_default = False
            item.version += 1
        db.flush()
    elif changes.get("is_default") is False and register.is_default:
        raise HTTPException(status_code=409, detail="Select another default cash register first")
    for field, value in changes.items():
        setattr(register, field, value)
    register.version += 1
    result = serialize_cash_register(db, register)
    audit(db, user, "cash_register.updated", "cash_register", register.id, register.business_id, changes)
    save_idempotent_response(db, scope, key, register.business_id, result)
    db.commit()
    return result


@api.delete("/cash/registers/{register_id}", tags=["cash"])
def delete_register_settings(
    register_id: int,
    payload: ArchiveRequest,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager")),
    db: Session = Depends(get_db),
):
    key = (idempotency_key or "").strip()
    if not key:
        raise HTTPException(status_code=422, detail="Idempotency-Key header is required")
    candidate = scoped_cash_register(db, user, register_id)
    register = db.scalar(
        select(CashRegister).where(CashRegister.id == candidate.id).with_for_update()
    )
    scope = f"settings.cash_register.{register.id}.archive"
    if existing := get_idempotent_response(db, scope, key, register.business_id):
        return existing
    assert_version(register.version, payload.expected_version)
    archive_register(db, register)
    result = serialize_cash_register(db, register)
    audit(db, user, "cash_register.archived", "cash_register", register.id, register.business_id)
    save_idempotent_response(db, scope, key, register.business_id, result)
    db.commit()
    return result


@api.get("/cash/sessions", tags=["cash"])
def list_cash_sessions(
    branch_id: int,
    status: str | None = None,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier")),
    db: Session = Depends(get_db),
):
    branch_for_user(db, user, branch_id)
    statement = select(CashSession).where(CashSession.branch_id == branch_id).order_by(CashSession.opened_at.desc())
    if user.cash_register_ids is not None:
        statement = statement.where(CashSession.register_id.in_(user.cash_register_ids))
    if status:
        statement = statement.where(CashSession.status == status)
    return [
        {
            "id": item.id,
            "register_id": item.register_id,
            "branch_id": item.branch_id,
            "status": item.status,
            "opening_amount": float(item.opening_amount),
            "expected_amount": float(cash_session_expected(db, item) if item.status == "open" else item.expected_amount),
            "declared_amount": float(item.declared_amount) if item.declared_amount is not None else None,
            "difference": float(item.difference) if item.difference is not None else None,
            "opened_at": item.opened_at,
            "closed_at": item.closed_at,
        }
        for item in db.scalars(statement)
    ]


@api.post("/cash/sessions/open", status_code=201, tags=["cash"])
def open_cash_session(
    payload: CashSessionOpen,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier")),
    db: Session = Depends(get_db),
):
    candidate = scoped_cash_register(db, user, payload.register_id)
    branch = branch_for_user(db, user, candidate.branch_id)
    register = lock_cash_register(
        db,
        business_id=branch.business_id,
        branch_id=branch.id,
        register_id=candidate.id,
    )
    existing = db.scalar(
        select(CashSession)
        .where(CashSession.register_id == register.id, CashSession.status == "open")
        .with_for_update()
    )
    if existing:
        raise HTTPException(status_code=409, detail="Cash register already has an open session")
    session = CashSession(
        business_id=branch.business_id,
        branch_id=branch.id,
        register_id=register.id,
        opening_amount=money(payload.opening_amount),
        opened_by=user.user_id,
    )
    db.add(session)
    db.flush()
    audit(db, user, "cash.opened", "cash_session", session.id, branch.business_id)
    db.commit()
    return {"id": session.id, "status": session.status, "opening_amount": float(session.opening_amount)}


@api.post("/cash/sessions/{session_id}/movements", status_code=201, tags=["cash"])
def create_cash_movement(
    session_id: int,
    payload: CashMovementCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier")),
    db: Session = Depends(get_db),
    background_tasks: BackgroundTasks = None,
):
    candidate = db.get(CashSession, session_id)
    if not candidate:
        raise HTTPException(status_code=404, detail="Open cash session not found")
    scoped_cash_register(db, user, candidate.register_id)
    branch_for_user(db, user, candidate.branch_id)
    scope = f"cash-session-movement:{candidate.id}"
    if existing := get_idempotent_response(db, scope, idempotency_key, candidate.business_id):
        return existing
    register = lock_cash_register(
        db,
        business_id=candidate.business_id,
        branch_id=candidate.branch_id,
        register_id=candidate.register_id,
    )
    if existing := get_idempotent_response(db, scope, idempotency_key, candidate.business_id):
        return existing
    session = db.scalar(
        select(CashSession)
        .where(
            CashSession.id == session_id,
            CashSession.register_id == register.id,
            CashSession.status == "open",
        )
        .with_for_update()
    )
    if not session:
        raise HTTPException(status_code=404, detail="Open cash session not found")
    movement = CashMovement(
        cash_session_id=session.id,
        movement_type=payload.movement_type,
        amount=money(payload.amount),
        payment_method=payload.payment_method,
        note=payload.note,
        created_by=user.user_id,
    )
    db.add(movement)
    session.version += 1
    db.flush()
    audit(
        db, user, "cash.movement_created", "cash_movement", movement.id, session.business_id,
        cash_audit_snapshot(movement, session, register), branch_id=session.branch_id,
        actor_display_name=actor_display_name(
            db, user, business_id=session.business_id, branch_id=session.branch_id,
        ),
    )
    result = {"id": movement.id, "expected_amount": float(cash_session_expected(db, session))}
    save_idempotent_response(db, scope, idempotency_key, session.business_id, result)
    db.commit()
    if background_tasks is not None:
        background_tasks.add_task(hub.broadcast, session.branch_id, "cash.movement_created",
                                  {"register_id": register.id, "movement_id": movement.id})
    return result


@api.post("/cash/sessions/{session_id}/close", tags=["cash"])
def close_cash_session(
    session_id: int,
    payload: CashSessionClose,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier")),
    db: Session = Depends(get_db),
):
    candidate = db.get(CashSession, session_id)
    if not candidate:
        raise HTTPException(status_code=404, detail="Open cash session not found")
    scoped_cash_register(db, user, candidate.register_id)
    branch_for_user(db, user, candidate.branch_id)
    register = lock_cash_register(
        db,
        business_id=candidate.business_id,
        branch_id=candidate.branch_id,
        register_id=candidate.register_id,
    )
    session = db.scalar(
        select(CashSession)
        .where(
            CashSession.id == session_id,
            CashSession.register_id == register.id,
            CashSession.status == "open",
        )
        .with_for_update()
    )
    if not session:
        raise HTTPException(status_code=404, detail="Open cash session not found")
    reconciliation = cash_reconciliation(db, session)
    expected = reconciliation["cash_expected"]
    session.expected_amount = expected
    session.declared_amount = money(payload.declared_amount)
    session.difference = money(session.declared_amount - expected)
    session.card_expected_amount = reconciliation["card_expected"]
    session.transfer_expected_amount = reconciliation["transfer_expected"]
    session.total_expected_amount = money(
        expected
        + session.card_expected_amount
        + session.transfer_expected_amount
    )
    session.total_difference = session.difference
    session.result = (
        "balanced"
        if session.difference == 0
        else "surplus"
        if session.difference > 0
        else "shortage"
    )
    session.status = "closed"
    session.closed_at = utcnow()
    session.closed_by = user.user_id
    session.actor_display_name = actor_display_name(
        db,
        user,
        business_id=session.business_id,
        branch_id=session.branch_id,
    )
    session.close_notes = payload.notes
    session.version += 1
    audit(db, user, "cash.closed", "cash_session", session.id, session.business_id, {"difference": float(session.difference)})
    db.commit()
    return {
        "id": session.id,
        "status": session.status,
        "expected_amount": float(session.expected_amount),
        "declared_amount": float(session.declared_amount),
        "difference": float(session.difference),
    }


@api.get("/cash/registers/{register_id}/cut-preview", tags=["cash"])
def preview_cash_cut(
    register_id: int,
    user: AuthContext = Depends(
        require_roles("superadmin", "owner", "manager", "cashier")
    ),
    db: Session = Depends(get_db),
):
    register = scoped_cash_register(db, user, register_id)
    branch_for_user(db, user, register.branch_id)
    return cut_preview(db, register)


@api.post("/cash/registers/{register_id}/cuts", status_code=201, tags=["cash"])
def create_cash_cut(
    register_id: int,
    payload: CashCutCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthContext = Depends(
        require_roles("superadmin", "owner", "manager", "cashier")
    ),
    db: Session = Depends(get_db),
    background_tasks: BackgroundTasks = None,
):
    if not idempotency_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key is required")
    candidate = scoped_cash_register(db, user, register_id)
    branch_for_user(db, user, candidate.branch_id)
    scope = f"cash-cut:{candidate.id}"
    digest = cash_request_digest(payload)
    existing = replay_cash_request(
        db,
        scope,
        idempotency_key,
        candidate.business_id,
        digest,
    )
    if existing:
        return existing

    register = lock_cash_register(
        db,
        business_id=candidate.business_id,
        branch_id=candidate.branch_id,
        register_id=candidate.id,
    )
    existing = replay_cash_request(
        db,
        scope,
        idempotency_key,
        register.business_id,
        digest,
    )
    if existing:
        return existing

    session, next_session = close_cash_cut(db, user, register, payload)
    result = {
        **cash_cut_detail(db, session, register),
        "next_period": {
            "id": next_session.id,
            "version": next_session.version,
            "opening_amount": float(next_session.opening_amount),
            "opened_at": next_session.opened_at,
        },
    }
    audit(
        db,
        user,
        "cash.cut_created",
        "cash_session",
        session.id,
        session.business_id,
        {
            **cash_cut_audit_snapshot(session, register),
            "register_id": register.id,
            "result": session.result,
            "reconciliation_status": result["reconciliation_status"],
            "has_discrepancy": result["has_discrepancy"],
            "total_difference": float(session.total_difference or 0),
            "pending_order_count": len(session.pending_orders_snapshot or []),
            "pending_orders_ignored": session.pending_orders_ignored,
            "next_session_id": next_session.id,
        },
        branch_id=session.branch_id,
        actor_display_name=session.actor_display_name,
    )
    save_cash_request(
        db,
        scope,
        idempotency_key,
        session.business_id,
        digest,
        result,
    )
    db.commit()
    if background_tasks is not None:
        background_tasks.add_task(hub.broadcast, session.branch_id, "cash.cut_created",
                                  {"register_id": register.id, "cut_id": session.id})
    return result


@api.get("/cash/cuts", tags=["cash"])
def list_cash_cuts(
    branch_id: int,
    date_from: date | None = None,
    date_to: date | None = None,
    register_id: int | None = None,
    cut_id: Annotated[int | None, Query(gt=0)] = None,
    created_by: Annotated[str | None, Query(min_length=1, max_length=120)] = None,
    include_creators: bool = False,
    result: str | None = None,
    reconciliation_status: str | None = None,
    has_discrepancy: bool | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, branch_id)
    if result is not None and result not in {"balanced", "surplus", "shortage"}:
        raise HTTPException(status_code=422, detail="Invalid cash cut result filter")
    if reconciliation_status is not None and reconciliation_status not in {"balanced", "surplus", "shortage", "mixed"}:
        raise HTTPException(status_code=422, detail="Invalid cash reconciliation status filter")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="date_from must not be after date_to")
    if register_id is not None:
        register = scoped_cash_register(db, user, register_id)
        if register.branch_id != branch.id:
            raise CodedHTTPException(
                404,
                "Cash register not found for this branch",
                "CASH_REGISTER_NOT_FOUND",
            )

    statement = (
        select(CashSession, CashRegister)
        .join(CashRegister, CashRegister.id == CashSession.register_id)
        .where(
            CashSession.business_id == branch.business_id,
            CashSession.branch_id == branch.id,
            CashSession.status == "closed",
            CashRegister.business_id == branch.business_id,
            CashRegister.branch_id == branch.id,
        )
    )
    if user.cash_register_ids is not None:
        statement = statement.where(CashSession.register_id.in_(user.cash_register_ids))
    authorized_cuts = statement
    if cut_id is not None:
        statement = statement.where(CashSession.id == cut_id)
    if created_by is not None:
        statement = statement.where(CashSession.closed_by == created_by)
    lima = ZoneInfo("America/Lima")
    if date_from:
        start = datetime.combine(date_from, time.min, tzinfo=lima).astimezone(timezone.utc)
        statement = statement.where(CashSession.closed_at >= start)
    if date_to:
        end = datetime.combine(
            date_to + timedelta(days=1),
            time.min,
            tzinfo=lima,
        ).astimezone(timezone.utc)
        statement = statement.where(CashSession.closed_at < end)
    if register_id is not None:
        statement = statement.where(CashSession.register_id == register_id)
    if result is not None:
        statement = statement.where(CashSession.result == result)
    state_expression, discrepancy_expression = reconciliation_expressions()
    if reconciliation_status is not None:
        statement = statement.where(state_expression == reconciliation_status)
    if has_discrepancy is not None:
        statement = statement.where(discrepancy_expression if has_discrepancy else ~discrepancy_expression)

    total = int(
        db.scalar(
            select(func.count()).select_from(statement.order_by(None).subquery())
        )
        or 0
    )
    rows = db.execute(
        statement
        .order_by(CashSession.closed_at.desc(), CashSession.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    page_data = {
        "items": [
            cut_history_item(db, session, register)
            for session, register in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": (total + page_size - 1) // page_size,
    }
    if include_creators:
        page_data["creators"] = cut_history_creators(db, authorized_cuts, branch)
        historical_registers = (
            authorized_cuts.with_only_columns(CashSession.register_id, CashRegister.name)
            .distinct().order_by(CashRegister.name, CashSession.register_id)
        )
        page_data["registers"] = [
            {"id": register_id, "name": name}
            for register_id, name in db.execute(historical_registers)
        ]
    return page_data


@api.get("/cash/cuts/{cut_id}", tags=["cash"])
def get_cash_cut(
    cut_id: int,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier")),
    db: Session = Depends(get_db),
):
    statement = (
        select(CashSession, CashRegister)
        .join(CashRegister, CashRegister.id == CashSession.register_id)
        .where(
            CashSession.id == cut_id,
            CashSession.status == "closed",
        )
    )
    if not user.is_superadmin:
        if user.business_id is None:
            raise CodedHTTPException(404, "Cash cut not found", "CASH_CUT_NOT_FOUND")
        statement = statement.where(CashSession.business_id == user.business_id)
        if user.branch_id is not None:
            statement = statement.where(CashSession.branch_id == user.branch_id)
        elif user.branch_ids is not None:
            statement = statement.where(CashSession.branch_id.in_(user.branch_ids))
    if user.cash_register_ids is not None:
        statement = statement.where(CashSession.register_id.in_(user.cash_register_ids))
    row = db.execute(statement).first()
    if not row:
        raise CodedHTTPException(404, "Cash cut not found", "CASH_CUT_NOT_FOUND")
    session, register = row
    return cash_cut_detail(db, session, register)


@api.get("/cash/registers/{register_id}/movements", tags=["cash"])
def list_register_movements(
    register_id: int,
    movement_id: int | None = Query(default=None, ge=1),
    branch_id: int | None = Query(default=None, ge=1),
    session_id: int | None = Query(default=None, ge=1),
    current_period: bool = False,
    movement_type: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier")),
    db: Session = Depends(get_db),
):
    register = scoped_cash_register(db, user, register_id)
    branch_for_user(db, user, register.branch_id)
    if branch_id is not None and register.branch_id != branch_id:
        raise CodedHTTPException(404, "Cash register not found for this branch", "CASH_REGISTER_NOT_FOUND")
    if session_id is not None and current_period:
        raise HTTPException(status_code=422, detail="Select a session or the current period, not both")
    if current_period:
        session_id = db.scalar(select(CashSession.id).where(
            CashSession.register_id == register.id, CashSession.business_id == register.business_id,
            CashSession.branch_id == register.branch_id, CashSession.status == "open",
        ))
    elif session_id is not None and not db.scalar(select(CashSession.id).where(
        CashSession.id == session_id, CashSession.register_id == register.id,
        CashSession.business_id == register.business_id, CashSession.branch_id == register.branch_id,
    )):
        raise CodedHTTPException(404, "Cash period not found", "CASH_SESSION_INVALID")
    allowed_types = {"income", "withdrawal", "expense", "refund"}
    if movement_type is not None and movement_type not in allowed_types:
        raise HTTPException(status_code=422, detail="Invalid cash movement type")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="date_from must not be after date_to")

    statement = (
        select(CashMovement, CashSession)
        .join(CashSession, CashSession.id == CashMovement.cash_session_id)
        .where(
            CashSession.business_id == register.business_id,
            CashSession.branch_id == register.branch_id,
            CashSession.register_id == register.id,
            CashMovement.movement_type.in_(allowed_types),
        )
    )
    lima = ZoneInfo("America/Lima")
    if session_id is not None:
        statement = statement.where(CashSession.id == session_id)
    elif current_period:
        statement = statement.where(False)
    if movement_id is not None:
        statement = statement.where(CashMovement.id == movement_id)
    if movement_type:
        statement = statement.where(CashMovement.movement_type == movement_type)
    if date_from:
        start = datetime.combine(date_from, time.min, tzinfo=lima).astimezone(timezone.utc)
        statement = statement.where(CashMovement.created_at >= start)
    if date_to:
        end = datetime.combine(
            date_to + timedelta(days=1),
            time.min,
            tzinfo=lima,
        ).astimezone(timezone.utc)
        statement = statement.where(CashMovement.created_at < end)

    total = int(
        db.scalar(
            select(func.count()).select_from(statement.order_by(None).subquery())
        )
        or 0
    )
    filtered = statement.order_by(None).subquery()
    aggregates = dict(db.execute(select(filtered.c.movement_type, func.coalesce(func.sum(filtered.c.amount), 0))
        .group_by(filtered.c.movement_type)).all())
    summary = {f"{kind}_amount": float(cash_money(aggregates.get(kind))) for kind in ("income", "withdrawal", "expense", "refund")}
    summary["signed_amount"] = float(cash_money(cash_money(aggregates.get("income")) - sum(
        (cash_money(aggregates.get(kind)) for kind in ("withdrawal", "expense", "refund")), Decimal("0"))))
    rows = db.execute(
        statement
        .order_by(CashMovement.created_at.desc(), CashMovement.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    return {
        "branch_id": register.branch_id,
        "session_id": session_id,
        "summary": summary,
        "register": {
            "id": register.id,
            "name": register.name,
            "active": bool(register.active and register.archived_at is None),
        },
        "items": [
            {
                "id": movement.id,
                "session_id": session.id,
                "register_id": register.id,
                "movement_type": movement.movement_type,
                "amount": float(movement.amount),
                "signed_amount": float(movement_signed_amount(movement)),
                "method": movement_method(movement),
                "payment_method": movement_method(movement),
                "order_id": movement.order_id,
                "note": movement.note,
                "created_by": actor_name_by_id(
                    db,
                    movement.created_by,
                    business_id=session.business_id,
                    branch_id=session.branch_id,
                ),
                "created_at": movement.created_at,
            }
            for movement, session in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": (total + page_size - 1) // page_size,
    }


@api.post(
    "/cash/registers/{register_id}/movements",
    status_code=201,
    tags=["cash"],
)
def create_register_movement(
    register_id: int,
    payload: CashRegisterMovementCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthContext = Depends(
        require_roles("superadmin", "owner", "manager", "cashier")
    ),
    db: Session = Depends(get_db),
    background_tasks: BackgroundTasks = None,
):
    if not idempotency_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key is required")
    candidate = scoped_cash_register(db, user, register_id)
    branch_for_user(db, user, candidate.branch_id)
    scope = f"cash-register-movement:{candidate.id}"
    digest = cash_request_digest(payload)
    existing = replay_cash_request(
        db,
        scope,
        idempotency_key,
        candidate.business_id,
        digest,
    )
    if existing:
        return existing

    register = lock_cash_register(
        db,
        business_id=candidate.business_id,
        branch_id=candidate.branch_id,
        register_id=candidate.id,
    )
    existing = replay_cash_request(
        db,
        scope,
        idempotency_key,
        register.business_id,
        digest,
    )
    if existing:
        return existing
    current_session = db.scalar(select(CashSession).where(
        CashSession.register_id == register.id, CashSession.status == "open",
    ).with_for_update().execution_options(populate_existing=True))
    assert_cash_period(current_session, payload.expected_session_id, provided="expected_session_id" in payload.model_fields_set)
    session, created = open_or_get_cash_session(
        db,
        register,
        actor_id=user.user_id,
    )
    current_version = 0 if created else session.version
    if payload.expected_version != current_version:
        raise CodedHTTPException(
            409,
            "Cash period changed while the movement was being recorded",
            "CASH_CUT_STALE",
        )
    movement = CashMovement(
        cash_session_id=session.id,
        movement_type=payload.movement_type,
        payment_method="cash",
        amount=cash_money(payload.amount),
        note=payload.note.strip(),
        created_by=user.user_id,
    )
    db.add(movement)
    session.version += 1
    db.flush()
    result = {
        "id": movement.id,
        "session_id": session.id,
        "register_id": register.id,
        "movement_type": movement.movement_type,
        "amount": float(movement.amount),
        "signed_amount": float(movement_signed_amount(movement)),
        "method": "cash",
        "payment_method": "cash",
        "order_id": None,
        "note": movement.note,
        "created_by": actor_display_name(
            db,
            user,
            business_id=session.business_id,
            branch_id=session.branch_id,
        ),
        "created_at": movement.created_at,
        "session_version": session.version,
    }
    audit(
        db,
        user,
        "cash.movement_created",
        "cash_movement",
        movement.id,
        session.business_id,
        cash_audit_snapshot(movement, session, register),
        branch_id=session.branch_id,
        actor_display_name=result["created_by"],
    )
    save_cash_request(
        db,
        scope,
        idempotency_key,
        session.business_id,
        digest,
        result,
    )
    db.commit()
    if background_tasks is not None:
        background_tasks.add_task(hub.broadcast, session.branch_id, "cash.movement_created",
                                  {"register_id": register.id, "movement_id": movement.id})
    return result


@api.get("/reservations/availability", tags=["reservations"])
def reservation_availability(
    branch_id: int,
    start_at: datetime,
    party_size: int = Query(ge=1, le=100),
    duration_minutes: int = Query(default=90, ge=15, le=480),
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter")),
    db: Session = Depends(get_db),
):
    branch_for_user(db, user, branch_id)
    tables = available_tables(db, branch_id, start_at, duration_minutes, party_size)
    return {"available": bool(tables), "tables": [serialize_table(table) for table in tables]}


@api.get("/reservations", tags=["reservations"])
def list_reservations(
    branch_id: int,
    start: datetime | None = None,
    end: datetime | None = None,
    status: str | None = None,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter")),
    db: Session = Depends(get_db),
):
    branch_for_user(db, user, branch_id)
    statement = select(Reservation).where(Reservation.branch_id == branch_id).order_by(Reservation.start_at)
    if start:
        statement = statement.where(Reservation.end_at >= start)
    if end:
        statement = statement.where(Reservation.start_at <= end)
    if status:
        statement = statement.where(Reservation.status == status)
    return [serialize_reservation(db, item) for item in db.scalars(statement)]


@api.post("/reservations", status_code=201, tags=["reservations"])
async def create_reservation_endpoint(
    payload: ReservationCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter")),
    db: Session = Depends(get_db),
):
    branch = scoped_branch_for_user(db, user, payload.branch_id)
    scope = f"reservation:{payload.branch_id}"
    existing = get_idempotent_response(db, scope, idempotency_key, branch.business_id)
    if existing:
        return existing
    reservation = create_reservation(db, user, payload)
    db.flush()
    result = serialize_reservation(db, reservation)
    save_idempotent_response(db, scope, idempotency_key, reservation.business_id, result)
    db.commit()
    await hub.broadcast(reservation.branch_id, "reservation.created", result)
    return result


@api.patch("/reservations/{reservation_id}", tags=["reservations"])
async def update_reservation_endpoint(
    reservation_id: int,
    payload: ReservationUpdate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter")),
    db: Session = Depends(get_db),
):
    preview = db.get(Reservation, reservation_id)
    if not preview:
        raise HTTPException(status_code=404, detail="Reservation not found")
    branch_for_user(db, user, preview.branch_id)
    previous_ids = set(db.scalars(select(ReservationTable.table_id).where(
        ReservationTable.reservation_id == reservation_id,
    )))
    requested_ids = set(payload.table_ids) if payload.table_ids is not None else previous_ids
    # Lock tables before reservations, matching creation and archive operations.
    locked = {table.id: table for table in lock_tables(
        db, previous_ids | requested_ids, preview.business_id, preview.branch_id,
    )}
    if not requested_ids.issubset(locked):
        raise HTTPException(status_code=422, detail="Invalid reservation table")
    reservation = next(iter(lock_rows(db, select(Reservation).where(
        Reservation.id == reservation_id,
    ), Reservation)), None)
    if set(db.scalars(select(ReservationTable.table_id).where(
        ReservationTable.reservation_id == reservation_id,
    ))) != previous_ids:
        raise HTTPException(status_code=409, detail="Reservation tables changed; refresh before editing")
    assert_version(reservation.version, payload.expected_version)
    values = payload.model_dump(exclude_unset=True, exclude={"expected_version", "duration_minutes", "table_ids"})
    start_at = payload.start_at or reservation.start_at
    duration = payload.duration_minutes or int((reservation.end_at - reservation.start_at).total_seconds() / 60)
    end_at = start_at + timedelta(minutes=duration)
    table_ids = sorted(requested_ids)
    next_status = payload.status or reservation.status
    if payload.table_ids is not None or next_status in {"confirmed", "seated"}:
        ensure_tables_active(db, [locked[table_id] for table_id in table_ids])
    if next_status in {"confirmed", "seated"}:
        conflicts = db.scalar(
            select(func.count(ReservationTable.table_id))
            .join(Reservation, Reservation.id == ReservationTable.reservation_id)
            .where(
                ReservationTable.table_id.in_(table_ids),
                Reservation.id != reservation.id,
                Reservation.status.in_(["confirmed", "seated"]),
                Reservation.start_at < end_at,
                Reservation.end_at > start_at,
            )
        )
        if conflicts:
            raise HTTPException(status_code=409, detail="One or more tables are already reserved")
    if payload.table_ids is not None:
        for link in db.scalars(select(ReservationTable).where(ReservationTable.reservation_id == reservation.id)):
            db.delete(link)
        db.flush()
        for table_id in table_ids:
            db.add(ReservationTable(reservation_id=reservation.id, table_id=table_id))
    for key, value in values.items():
        setattr(reservation, key, value)
    reservation.start_at = start_at
    reservation.end_at = end_at
    reservation.version += 1
    if payload.status == "seated":
        for table_id in table_ids:
            table = locked[table_id]
            table.status = "occupied"
            table.version += 1
    if payload.status in {"completed", "cancelled", "no_show"}:
        for table_id in table_ids:
            table = locked.get(table_id)
            if table and table.archived_at is None and table.status == "reserved":
                table.status = "available"
                table.version += 1
    audit(db, user, "reservation.updated", "reservation", reservation.id, reservation.business_id, values)
    db.commit()
    result = serialize_reservation(db, reservation)
    await hub.broadcast(reservation.branch_id, "reservation.updated", result)
    return result


@api.get("/delivery/couriers", tags=["delivery"])
def list_couriers(
    branch_id: int,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "dispatcher", "cashier")),
    db: Session = Depends(get_db),
):
    branch_for_user(db, user, branch_id)
    return [
        {"id": item.id, "name": item.name, "phone": item.phone, "status": item.status, "active": item.active}
        for item in db.scalars(select(Courier).where(Courier.branch_id == branch_id).order_by(Courier.name))
    ]


@api.post("/delivery/couriers", status_code=201, tags=["delivery"])
def create_courier(
    payload: CourierCreate,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "dispatcher")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, payload.branch_id)
    courier = Courier(business_id=branch.business_id, **payload.model_dump())
    db.add(courier)
    db.commit()
    db.refresh(courier)
    return {"id": courier.id, "name": courier.name, "phone": courier.phone, "status": courier.status}


@api.get("/delivery/orders", tags=["delivery"])
def list_delivery_orders(
    branch_id: int,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "dispatcher", "cashier")),
    db: Session = Depends(get_db),
):
    branch_for_user(db, user, branch_id)
    orders = list(
        db.scalars(
            select(Order)
            .where(Order.branch_id == branch_id, Order.channel == "delivery", Order.status != "closed")
            .options(selectinload(Order.items))
            .order_by(Order.created_at.desc())
        )
    )
    assignments = {
        item.order_id: item
        for item in db.scalars(select(DeliveryAssignment).where(DeliveryAssignment.branch_id == branch_id))
    }
    result = []
    for order in orders:
        if delivery_service(order) != "own":
            continue
        assignment = assignments.get(order.id)
        result.append(
            {
                "order": serialize_pos_order(order),
                "delivery": {
                    "id": assignment.id,
                    "courier_id": assignment.courier_id,
                    "status": assignment.status,
                    "tracking_code": assignment.tracking_code,
                    "estimated_at": assignment.estimated_at,
                }
                if assignment
                else None,
            }
        )
    return result


@api.post("/delivery/orders/{order_id}/assign", tags=["delivery"])
async def assign_delivery(
    order_id: int,
    payload: DeliveryAssign,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "dispatcher")),
    db: Session = Depends(get_db),
):
    order = load_order(db, order_id, for_update=True)
    ensure_branch_scope(user, order.business_id, order.branch_id)
    if payload.expected_version is not None:
        assert_version(order.version, payload.expected_version)
    if order.channel != "delivery":
        raise HTTPException(status_code=422, detail="Order is not a delivery")
    if order.status in {"dispatched", "delivered", "closed", "cancelled"}:
        raise CodedHTTPException(409, "Order no longer accepts a delivery assignment", "ORDER_ITEMS_LOCKED")
    if delivery_service(order) != "own":
        raise HTTPException(status_code=409, detail="Este pedido usa un servicio externo, no reparto propio.")
    if payload.courier_id:
        courier = db.get(Courier, payload.courier_id)
        if not courier or courier.branch_id != order.branch_id or not courier.active:
            raise HTTPException(status_code=422, detail="Courier is not available for this branch")
        courier.status = "busy"
    assignment = db.scalar(select(DeliveryAssignment).where(DeliveryAssignment.order_id == order.id).with_for_update())
    if assignment and (assignment.dispatched_at or assignment.delivered_at):
        raise CodedHTTPException(409, "Delivery already dispatched", "ORDER_ITEMS_LOCKED")
    if not assignment:
        assignment = DeliveryAssignment(
            business_id=order.business_id,
            branch_id=order.branch_id,
            order_id=order.id,
            address=order.delivery_address or {},
            fee=order.delivery_fee,
            tracking_code=uuid4().hex[:12].upper(),
        )
        db.add(assignment)
    assignment.courier_id = payload.courier_id
    assignment.estimated_at = payload.estimated_at
    assignment.status = "assigned" if payload.courier_id else "ready"
    assignment.address = dict(order.delivery_address or {})
    assignment.fee = order.delivery_fee
    order.version += 1
    audit(db, user, "delivery.assigned", "order", order.id, order.business_id)
    db.commit()
    result = {"order_id": order.id, "courier_id": assignment.courier_id, "status": assignment.status, "tracking_code": assignment.tracking_code}
    await hub.broadcast(order.branch_id, "delivery.updated", result)
    return result


@api.post("/delivery/orders/{order_id}/transition", tags=["delivery"])
async def transition_delivery(
    order_id: int,
    payload: DeliveryTransition,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "dispatcher")),
    db: Session = Depends(get_db),
):
    order = load_order(db, order_id, for_update=True)
    ensure_branch_scope(user, order.business_id, order.branch_id)
    if payload.expected_version is not None:
        assert_version(order.version, payload.expected_version)
    if order.channel != "delivery" or order.status in {"cancelled", "closed"}:
        raise CodedHTTPException(409, "Order no longer has an active delivery", "ORDER_ITEMS_LOCKED")
    assignment = db.scalar(select(DeliveryAssignment).where(DeliveryAssignment.order_id == order.id))
    if not assignment:
        raise HTTPException(status_code=404, detail="Delivery assignment not found")
    allowed = {
        "preparing": {"ready", "cancelled"},
        "ready": {"assigned", "dispatched", "cancelled"},
        "assigned": {"dispatched", "cancelled"},
        "dispatched": {"delivered", "cancelled"},
    }
    if payload.status != assignment.status and payload.status not in allowed.get(assignment.status, set()):
        raise HTTPException(status_code=409, detail="Invalid delivery transition")
    previous_status = assignment.status
    if payload.status in {"dispatched", "delivered"}:
        from .agent_delivery_payments import ensure_transition_evidence
        ensure_transition_evidence(db, order, payload.status)
        ensure_dispatch(db, order, payload.status, user=user, delivery_collection=payload.delivery_collection,
            reason=payload.reason, expected_version=payload.expected_version)
    elif payload.delivery_collection:
        raise CodedHTTPException(422, "Courier collection is only applicable when completing delivery", "DELIVERY_COLLECTION_NOT_APPLICABLE")
    assignment.status = payload.status
    if payload.status == "dispatched":
        assignment.dispatched_at = utcnow()
        order.status = "dispatched"
    if payload.status == "delivered":
        assignment.delivered_at = utcnow()
        order.status = "delivered"
        if assignment.courier_id:
            courier = db.get(Courier, assignment.courier_id)
            if courier:
                courier.status = "available"
    if payload.status == "cancelled":
        transition_order(db, user, order, "cancelled")
    if payload.status != previous_status and payload.status in {"dispatched", "delivered", "cancelled"}:
        create_integration_event(
            db,
            order,
            f"order.{payload.status}",
            {"status": payload.status},
        )
    order.version += 1
    audit(db, user, f"delivery.{payload.status}", "order", order.id, order.business_id)
    db.commit()
    result = {"order_id": order.id, "status": assignment.status, "order_status": order.status}
    await hub.broadcast(order.branch_id, "delivery.updated", result)
    return result


@api.get("/reports/dashboard", tags=["reports"])
def get_dashboard_report(
    branch_id: int,
    date_from: date,
    date_to: date,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "sales_analyst")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, branch_id)
    return dashboard_report(db, branch.business_id, branch.id, date_from, date_to)


@api.get("/reports/daily", tags=["reports"])
def daily_report(
    branch_id: int,
    day: date | None = None,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "sales_analyst")),
    db: Session = Depends(get_db),
):
    branch = branch_for_user(db, user, branch_id)
    from zoneinfo import ZoneInfo

    local_day = day or datetime.now(ZoneInfo("America/Lima")).date()
    local_start = datetime.combine(local_day, time.min, tzinfo=ZoneInfo("America/Lima"))
    local_end = local_start + timedelta(days=1)
    start_utc = local_start.astimezone(timezone.utc)
    end_utc = local_end.astimezone(timezone.utc)
    orders = list(
        db.scalars(
            select(Order)
            .where(
                Order.branch_id == branch.id,
                Order.created_at >= start_utc,
                Order.created_at < end_utc,
                Order.status != "cancelled",
            )
            .options(selectinload(Order.items))
        )
    )
    closed_orders = [order for order in orders if order.status == "closed"]
    payments = list(
        db.scalars(
            select(Payment)
            .join(Order, Order.id == Payment.order_id)
            .where(
                Order.branch_id == branch.id,
                Payment.received_at >= start_utc,
                Payment.received_at < end_utc,
                Payment.status == "confirmed",
            )
        )
    )
    by_channel: dict[str, float] = {}
    product_totals: dict[str, dict] = {}
    for order in closed_orders:
        by_channel[order.channel] = by_channel.get(order.channel, 0) + float(order.total)
        for item in order.items:
            entry = product_totals.setdefault(item.product_name, {"name": item.product_name, "quantity": 0.0, "sales": 0.0})
            entry["quantity"] += float(item.quantity)
            entry["sales"] += float(item.line_total)
    by_payment: dict[str, float] = {}
    for payment in payments:
        by_payment[payment.method] = by_payment.get(payment.method, 0) + float(payment.amount)
    gross_sales = sum(float(order.total) for order in closed_orders)
    return {
        "day": local_day.isoformat(),
        "branch": serialize_branch(branch),
        "orders": len(orders),
        "closed_orders": len(closed_orders),
        "gross_sales": round(gross_sales, 2),
        "average_ticket": round(gross_sales / len(closed_orders), 2) if closed_orders else 0,
        "by_channel": by_channel,
        "by_payment_method": by_payment,
        "top_products": sorted(product_totals.values(), key=lambda item: item["sales"], reverse=True)[:10],
    }


def evidence_values(metadata: dict, analysis: dict) -> dict:
    def parsed_datetime(value):
        if isinstance(value, datetime):
            return value
        if isinstance(value, str) and value:
            try:
                return datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        return None

    amount = metadata.get("amount_detected")
    if amount is None:
        amount = analysis.get("amount")
    confidence = metadata.get("confidence")
    if confidence is None:
        confidence = analysis.get("confidence")
    security_code = metadata.get("security_code") or analysis.get("security_code")
    if isinstance(security_code, str):
        security_code = security_code.strip()
    if not isinstance(security_code, str) or len(security_code) != 3 or not security_code.isascii() or not security_code.isdigit():
        security_code = None
    return {
        "provider": metadata.get("provider") or analysis.get("provider") or "unknown",
        "amount_detected": money(amount) if amount not in {None, ""} else None,
        "operation_number": metadata.get("operation_number") or analysis.get("operation_number"),
        "security_code": security_code,
        "whatsapp_message_id": metadata.get("whatsapp_message_id"),
        "occurred_at": parsed_datetime(metadata.get("occurred_at") or analysis.get("occurred_at")),
        "recipient": metadata.get("recipient") or analysis.get("recipient"),
        "confidence": Decimal(str(confidence)) if confidence not in {None, ""} else None,
        "warnings": analysis.get("warnings") if isinstance(analysis.get("warnings"), list) else [],
    }


def determine_evidence_status(db: Session, order: Order, values: dict) -> str:
    # Vision extracts metadata, but a human remains the source of truth for payment approval.
    return "under_review"


def ensure_payment_evidence_upload_allowed(db: Session, order: Order) -> None:
    if order.status in {"cancelled", "closed"}:
        raise CodedHTTPException(409, "Order no longer accepts a payment receipt", "ORDER_ITEMS_LOCKED")
    existing_status = db.scalar(
        select(PaymentEvidence.status)
        .where(
            PaymentEvidence.order_id == order.id,
            PaymentEvidence.payment_request_id.is_(None),
            PaymentEvidence.status.in_([*ORDER_REVIEW_EVIDENCE_STATUSES, "paid"]),
        )
        .order_by(PaymentEvidence.created_at.desc(), PaymentEvidence.id.desc())
        .limit(1)
    )
    if existing_status == "paid" or order.payment_status == "paid":
        raise CodedHTTPException(
            409,
            "Payment was already approved for this order",
            "PAYMENT_ALREADY_APPROVED",
        )
    if existing_status in ORDER_REVIEW_EVIDENCE_STATUSES:
        raise CodedHTTPException(
            409,
            "Resolve the current payment evidence before uploading another image",
            "PAYMENT_EVIDENCE_UNDER_REVIEW",
        )


def serialize_payment_evidence(evidence: PaymentEvidence) -> dict:
    return {
        "id": evidence.id,
        "business_id": evidence.business_id,
        "order_id": evidence.order_id,
        "provider": evidence.provider,
        "payment_request_id": evidence.payment_request_id,
        "expected_amount": (evidence.analysis or {}).get("expected_amount"),
        "requires_financial_review": bool((evidence.analysis or {}).get("requires_financial_review")),
        "financial_review": (evidence.analysis or {}).get("financial_review"),
        "amount_detected": float(evidence.amount_detected) if evidence.amount_detected is not None else None,
        "operation_number": evidence.operation_number,
        "security_code": evidence.security_code,
        "whatsapp_message_id": evidence.whatsapp_message_id,
        "occurred_at": evidence.occurred_at,
        "recipient": evidence.recipient,
        "confidence": float(evidence.confidence) if evidence.confidence is not None else None,
        "status": evidence.status,
        "rejection_reason": evidence.rejection_reason,
        "reviewed_by": evidence.reviewed_by,
        "reviewed_at": evidence.reviewed_at,
        "analysis": evidence.analysis,
        "warnings": evidence.warnings,
        "image_url": f"/api/v1/payment-evidence/{evidence.id}/image",
        "created_at": evidence.created_at,
        "updated_at": evidence.updated_at,
    }


@api.get("/payment-evidence", tags=["payments"])
def list_payment_evidence(
    branch_id: int,
    status_filter: str | None = Query(default=None, alias="status"),
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier")),
    db: Session = Depends(get_db),
):
    branch_for_user(db, user, branch_id)
    statement = (
        select(PaymentEvidence)
        .join(Order, Order.id == PaymentEvidence.order_id)
        .where(Order.branch_id == branch_id, *order_access_filters(user))
        .order_by(PaymentEvidence.created_at.desc())
    )
    if status_filter:
        statement = statement.where(PaymentEvidence.status == status_filter)
    return [serialize_payment_evidence(item) for item in db.scalars(statement)]


@api.get("/payment-evidence/{evidence_id}/image", tags=["payments"])
async def get_payment_evidence_image(
    evidence_id: int,
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier")),
    db: Session = Depends(get_db),
):
    evidence = scoped_payment_evidence_for_user(db, user, evidence_id)
    try:
        data, content_type = await load_private_file(evidence.storage_path)
    except (FileNotFoundError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=404, detail="Payment evidence image not found") from exc
    return Response(content=data, media_type=content_type, headers={"Cache-Control": "private, no-store"})


@api.post("/orders/{order_id}/payment-evidence", status_code=201, tags=["payments"])
async def upload_payment_evidence(
    order_id: int,
    file: UploadFile = File(...),
    provider: str = Form(...),
    amount_detected: Decimal | None = Form(default=None),
    operation_number: str | None = Form(default=None),
    security_code: str | None = Form(default=None),
    whatsapp_message_id: str | None = Form(default=None),
    occurred_at: datetime | None = Form(default=None),
    recipient: str | None = Form(default=None),
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier", "waiter")),
    db: Session = Depends(get_db),
):
    order = scoped_order_for_user(db, user, order_id, for_update=True)
    ensure_payment_evidence_upload_allowed(db, order)
    content_type = file.content_type or "application/octet-stream"
    if not content_type.startswith("image/"):
        raise HTTPException(status_code=422, detail="Payment evidence must be an image")
    data = await file.read()
    if not data:
        raise HTTPException(status_code=422, detail="Payment evidence image is empty")
    if len(data) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Payment evidence exceeds 10 MB")
    storage_path = await store_private_file(data, file.filename or "evidence.png", content_type)
    analysis = await analyze_payment_image(data, content_type)
    metadata = {
        "provider": provider.lower(),
        "amount_detected": amount_detected,
        "operation_number": operation_number,
        "security_code": security_code,
        "whatsapp_message_id": whatsapp_message_id,
        "occurred_at": occurred_at,
        "recipient": recipient,
    }
    values = evidence_values(metadata, analysis)
    evidence = PaymentEvidence(
        business_id=order.business_id,
        order_id=order.id,
        storage_path=storage_path,
        image_sha256=hashlib.sha256(data).hexdigest(),
        analysis=analysis,
        **values,
    )
    evidence.status = determine_evidence_status(db, order, values)
    db.add(evidence)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        try:
            await delete_private_file(storage_path)
        except (FileNotFoundError, httpx.HTTPError, OSError):
            pass
        integrity_detail = str(exc.orig).lower()
        if (
            "uq_payment_evidence_one_open_per_order" in integrity_detail
            or "payment_evidence.order_id" in integrity_detail
        ):
            raise CodedHTTPException(
                409,
                "Resolve the current payment evidence before uploading another image",
                "PAYMENT_EVIDENCE_UNDER_REVIEW",
            ) from exc
        raise HTTPException(status_code=409, detail="Payment operation number was already used") from exc
    if order.status in {"draft", "pending_confirmation"}:
        confirm_order(db, user, order)
    order.payment_method = values["provider"]
    order.payment_status = "evidence_received"
    order.submitted_at = order.submitted_at or utcnow()
    order.version += 1
    audit(db, user, "payment_evidence.created", "payment_evidence", evidence.id, order.business_id)
    db.commit()
    result = serialize_payment_evidence(evidence)
    await hub.broadcast(order.branch_id, "payment_evidence.created", result)
    return result


@api.post("/payment-evidence/{evidence_id}/review", tags=["payments"])
async def review_payment_evidence(
    evidence_id: int,
    payload: EvidenceReview,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: AuthContext = Depends(require_roles("superadmin", "owner", "manager", "cashier")),
    db: Session = Depends(get_db),
):
    evidence = scoped_payment_evidence_for_user(
        db,
        user,
        evidence_id,
        for_update=False,
    )
    order = scoped_order_for_user(db, user, evidence.order_id, for_update=True)
    evidence = scoped_payment_evidence_for_user(db, user, evidence_id, for_update=True)
    if payload.approve and (user.cash_register_ids is not None or order.checkout_register_id is not None):
        checkout_register(db, user, order, payload.register_id)
    if payload.allocation:
        from .agent_checkout_api import replay, finish
        from .agent_delivery_payments import review_receipt_allocation
        scope = f"evidence-allocation-review:{evidence.id}"
        previous, digest = replay(db, order, scope, idempotency_key, payload)
        if previous is not None:
            return previous
        tickets, event = review_receipt_allocation(db, user, order, evidence, payload)
        db.flush()
        result = {"order": serialize_pos_order(order), "evidence": serialize_payment_evidence(evidence),
            "tickets": [serialize_ticket(ticket, order=order) for ticket in tickets],
            "command_committed": bool(tickets), "appended_item_ids": [],
            "notification": {"event_id": event.id if event else None, "queued": bool(event),
                "recipient_available": bool(order.whatsapp_chat_id or order.customer_phone)}}
        return await finish(db, order, scope, idempotency_key, digest, result)
    if order.source in AGENT_SOURCES and evidence.payment_request_id is None:
        from .agent_original_payment import require_current_original_evidence
        require_current_original_evidence(order, evidence)
    if evidence.payment_request_id:
        from .agent_checkout_api import replay, finish
        if payload.expected_version is None:
            raise HTTPException(422, "expected_version is required for an additional receipt")
        scope = f"payment-request-review:{evidence.id}"
        previous, digest = replay(db, order, scope, idempotency_key, payload)
        if previous is not None:
            return previous
        event = review_request(db, user, order, evidence, payload)
        db.flush()
        addition = getattr(order, "_agent_addition_result", {})
        result = {"order": serialize_pos_order(order), "evidence": serialize_payment_evidence(evidence),
                  "tickets": [serialize_ticket(ticket, order=order) for ticket in addition.get("tickets", [])],
                  "appended_item_ids": [item.id for item in addition.get("items", [])],
                  "command_committed": bool(addition.get("tickets")),
                  "notification": {"event_id": event.id if event else None, "queued": bool(event),
                                   "recipient_available": bool(order.whatsapp_chat_id or order.customer_phone)}}
        return await finish(db, order, scope, idempotency_key, digest, result)
    initial_review_digest = None
    initial_review_scope = f"initial-payment-review:{evidence.id}"
    if idempotency_key:
        from .agent_checkout_api import replay
        previous, initial_review_digest = replay(db, order, initial_review_scope, idempotency_key, payload)
        if previous is not None:
            return previous
    assert_version(order.version, payload.expected_version)
    recipient_available = bool(order.whatsapp_chat_id or order.customer_phone)
    other_paid_evidence = db.scalar(
        select(PaymentEvidence.id).where(
            PaymentEvidence.order_id == order.id,
            PaymentEvidence.id != evidence.id,
            PaymentEvidence.payment_request_id.is_(None),
            PaymentEvidence.status == "paid",
        ).limit(1)
    )
    if evidence.status in ORDER_REVIEW_EVIDENCE_STATUSES and (
        other_paid_evidence is not None or order.payment_status == "paid"
    ):
        evidence.status = "superseded"
        evidence.rejection_reason = "Another payment was already approved"
        evidence.reviewed_by = user.user_id
        evidence.reviewed_at = utcnow()
        audit(
            db,
            user,
            "payment_evidence.superseded",
            "payment_evidence",
            evidence.id,
            evidence.business_id,
        )
        db.commit()
    if evidence.status in {"paid", "rejected", "superseded"}:
        event_type = {
            "paid": "payment.approved",
            "rejected": "payment.rejected",
        }.get(evidence.status)
        notification_event = (
            db.scalar(
                select(IntegrationEvent)
                .where(
                    IntegrationEvent.branch_id == order.branch_id,
                    IntegrationEvent.aggregate_type == "order",
                    IntegrationEvent.aggregate_id == str(order.id),
                    IntegrationEvent.event_type == event_type,
                )
                .order_by(IntegrationEvent.created_at.desc())
            )
            if event_type
            else None
        )
        result = {
            "evidence": serialize_payment_evidence(evidence),
            "order": serialize_pos_order(order),
            "notification": {
                "event_id": notification_event.id if notification_event else None,
                "event_type": event_type,
                "recipient_available": recipient_available,
                "queued": bool(
                    notification_event
                    and recipient_available
                    and notification_event.acknowledged_at is None
                ),
                "acknowledged": bool(notification_event and notification_event.acknowledged_at),
            },
        }
        if initial_review_digest:
            save_idempotent_response(db, initial_review_scope, idempotency_key, order.business_id,
                {"request_digest": initial_review_digest, "result": result})
            db.commit()
        return result
    evidence.reviewed_by = user.user_id
    evidence.reviewed_at = utcnow()
    notification_event: IntegrationEvent | None = None
    released_table_id: int | None = None
    agent_kitchen_already_released = order.source in AGENT_SOURCES and bool(db.scalar(
        select(KitchenTicket.id).where(KitchenTicket.order_id == order.id).limit(1)))
    if not payload.approve:
        evidence.status = "rejected"
        evidence.rejection_reason = payload.note or "Rejected by cashier"
        order.payment_status = "rejected"
        if order.status not in {"cancelled", "closed"} and not requests_for_order(db, order) and not (evidence.analysis or {}).get("requires_financial_review") and not agent_kitchen_already_released:
            released_table_id = order.table_id
            db.flush()
            transition_order(db, user, order, "cancelled")
        if recipient_available:
            notification_event = create_integration_event(
                db,
                order,
                "payment.rejected",
                {"evidence_id": evidence.id, "reason": evidence.rejection_reason},
            )
    else:
        if not evidence.image_sha256 or not evidence.storage_path:
            raise HTTPException(status_code=409, detail="Payment evidence has no persisted image")
        financial_review = bool((evidence.analysis or {}).get("requires_financial_review"))
        if financial_review and (not (payload.note or "").strip() or payload.confirmed_amount is None or payload.expected_version is None):
            raise CodedHTTPException(422, "Confirm the real received amount and acknowledge the delivery change", "FINANCIAL_REVIEW_REQUIRED")
        amount = money((evidence.analysis or {}).get("expected_amount", order.total))
        remaining = money(order.total) - money(
            db.scalar(
                select(func.coalesce(func.sum(Payment.amount), 0)).where(
                    Payment.order_id == order.id,
                    Payment.status == "confirmed",
                )
            )
        )
        amount = money(payload.confirmed_amount) if financial_review else min(money(amount), remaining)
        if financial_review and amount < min(money((evidence.analysis or {}).get("expected_amount", order.total)), remaining):
            raise CodedHTTPException(422, "The original order is not fully covered by this receipt", "PAYMENT_AMOUNT_INSUFFICIENT")
        if amount <= 0:
            raise HTTPException(status_code=409, detail="Order has no outstanding balance")
        payment = add_payment(
            db,
            user,
            order,
            PaymentCreate(
                method=evidence.provider if evidence.provider in {"yape", "plin"} else "transfer",
                amount=amount,
                register_id=payload.register_id,
                external_reference=evidence.operation_number,
                note=payload.note or "Approved payment evidence",
            ),
            allow_reviewed_overpayment=financial_review,
        )
        evidence.status = "paid"
        superseded_at = utcnow()
        other_pending_evidence = list(
            db.scalars(
                select(PaymentEvidence)
                .where(
                    PaymentEvidence.order_id == order.id,
                    PaymentEvidence.id != evidence.id,
                    PaymentEvidence.payment_request_id.is_(None),
                    PaymentEvidence.status.in_(ORDER_REVIEW_EVIDENCE_STATUSES),
                )
                .with_for_update()
            )
        )
        for other_evidence in other_pending_evidence:
            other_evidence.status = "superseded"
            other_evidence.rejection_reason = "Another payment evidence was approved"
            other_evidence.reviewed_by = user.user_id
            other_evidence.reviewed_at = superseded_at
        # A method change cannot send a second command or rewind a ready,
        # dispatched or delivered order that already entered kitchen.
        existing_kitchen = list(db.scalars(select(KitchenTicket).where(KitchenTicket.order_id == order.id)))
        preserved_kitchen = order.source in AGENT_SOURCES and bool(existing_kitchen)
        tickets = [] if preserved_kitchen else send_order_to_kitchen(db, user, order)
        if financial_review:
            evidence.analysis = {**evidence.analysis, "requires_financial_review": False,
                "financial_review_acknowledgement": {"actor_id": user.user_id, "amount": str(amount),
                    "order_version": order.version, "note": payload.note}}
        if recipient_available and (tickets or preserved_kitchen):
            notification_event = create_integration_event(
                db,
                order,
                "payment.approved",
                {
                    "evidence_id": evidence.id,
                    "payment_id": payment.id,
                    "sent_to_kitchen": bool(tickets),
                    "purpose": "initial",
                    "payment_method": evidence.provider,
                    "payment_approved": True,
                    "kitchen_release": "previously_released" if preserved_kitchen else "released_now",
                    "ticket_ids": [ticket.id for ticket in tickets],
                    "original_payment_method_change": preserved_kitchen,
                    "status": order.status,
                    "message": (
                        "¡Pago confirmado! El pedido conserva su estado actual en el restaurante."
                        if preserved_kitchen else "¡Pago confirmado! Tu pedido fue aprobado y se envió a cocina. "
                        + (
                            "Te avisaremos cuando esté listo. 🍕"
                            if order.channel == "delivery"
                            else "Te avisaremos cuando esté listo para que puedas venir al local. 🍕"
                        )
                    ),
                },
            )
        from .agent_checkout import resume_base_additions
        if order.source in AGENT_SOURCES:
            resume_base_additions(db, user, order)
    audit(db, user, f"payment_evidence.{evidence.status}", "payment_evidence", evidence.id, evidence.business_id)
    db.flush()
    result = {
        "evidence": serialize_payment_evidence(evidence),
        "order": serialize_pos_order(load_order(db, order.id)),
        "notification": {
            "event_id": notification_event.id if notification_event else None,
            "event_type": notification_event.event_type if notification_event else None,
            "recipient_available": recipient_available,
            "queued": bool(
                notification_event
                and recipient_available
                and notification_event.acknowledged_at is None
            ),
            "acknowledged": bool(notification_event and notification_event.acknowledged_at),
        },
    }
    if initial_review_digest:
        save_idempotent_response(db, initial_review_scope, idempotency_key, order.business_id,
            {"request_digest": initial_review_digest, "result": result})
    db.commit()
    if released_table_id is not None:
        released_table = db.get(RestaurantTable, released_table_id)
        if released_table is not None:
            await hub.broadcast(
                released_table.branch_id,
                "table.updated",
                serialize_table(released_table),
            )
    await hub.broadcast(order.branch_id, "payment_evidence.reviewed", result)
    return result


@api.get("/public/{business_slug}/menu", tags=["public"])
def public_menu(
    business_slug: str,
    branch_slug: str | None = None,
    db: Session = Depends(get_db),
):
    business = db.scalar(select(Business).where(Business.slug == business_slug, Business.status == "active"))
    if not business:
        raise HTTPException(status_code=404, detail="Restaurant not found")
    branch_statement = select(Branch).where(Branch.business_id == business.id, Branch.active.is_(True))
    if branch_slug:
        branch_statement = branch_statement.where(Branch.slug == branch_slug)
    branch = db.scalar(branch_statement.order_by(Branch.id))
    if not branch:
        raise HTTPException(status_code=404, detail="Restaurant branch not found")
    categories = list(
        db.scalars(
            select(Category)
            .where(Category.branch_id == branch.id, Category.active.is_(True))
            .order_by(Category.sort_order, Category.name)
        )
    )
    active_category_ids = {category.id for category in categories}
    products = list(
        db.scalars(
            select(Product).where(Product.branch_id == branch.id, Product.available.is_(True)).order_by(Product.sort_order, Product.name)
        )
    )
    products = [
        product
        for product in products
        if (product.category_id is None or product.category_id in active_category_ids)
        and any(channel.startswith("digital_") for channel in product.service_channels)
        and product_selection_unavailable_reason(db, product) is None
    ]
    promotions = list(
        db.scalars(
            select(Promotion)
            .where(
                Promotion.business_id == business.id,
                Promotion.branch_id == branch.id,
                Promotion.active.is_(True),
                Promotion.archived_at.is_(None),
            )
            .options(selectinload(Promotion.targets))
            .order_by(Promotion.sort_order, Promotion.name, Promotion.id)
        )
    )
    promotions = [
        promotion
        for promotion in promotions
        if promotion_is_active(promotion)
        and any(channel.startswith("digital_") for channel in promotion.service_channels)
    ]
    return {
        "business": {"id": business.id, "slug": business.slug, "name": business.name, "logo_url": business.logo_url},
        "branch": serialize_branch(branch),
        "categories": [{"id": item.id, "name": item.name, "color": item.color} for item in categories],
        "products": [
            {
                "id": item.id,
                "category_id": item.category_id,
                "name": item.name,
                "description": item.description,
                "price": float(item.price),
                "image_url": product_image_url(item),
                "service_channels": item.service_channels,
                "variants": [
                    {
                        "id": variant.id,
                        "name": variant.name,
                        "price_delta": float(variant.price_delta),
                    }
                    for variant in db.scalars(
                        select(ProductVariant)
                        .where(
                            ProductVariant.product_id == item.id,
                            ProductVariant.active.is_(True),
                            ProductVariant.available.is_(True),
                        )
                        .order_by(ProductVariant.id)
                    )
                ],
            }
            for item in products
        ],
        "promotions": [serialize_promotion(promotion) for promotion in promotions],
    }


def public_product_image_path(product_id: int, db: Session = Depends(get_db)) -> str:
    # Finish the catalog read in a worker and return the connection before fetching the file.
    with db:
        image = db.execute(
            select(Product.image_storage_path, Product.service_channels)
            .join(Branch, Branch.id == Product.branch_id)
            .join(Business, Business.id == Product.business_id)
            .where(
                Product.id == product_id,
                Product.available.is_(True),
                Branch.active.is_(True),
                Business.status == "active",
                or_(Product.category_id.is_(None), select(Category.id).where(
                    Category.id == Product.category_id,
                    Category.branch_id == Product.branch_id,
                    Category.active.is_(True),
                ).exists()),
            )
        ).one_or_none()
    if not image or not image.image_storage_path or not any(channel.startswith("digital_") for channel in image.service_channels):
        raise HTTPException(status_code=404, detail="Product image not found")
    return image.image_storage_path


@api.get("/public/catalog/products/{product_id}/image", tags=["public"])
async def get_public_product_image(storage_path: str = Depends(public_product_image_path)):
    try:
        data, content_type = await load_private_file(storage_path)
    except (FileNotFoundError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=404, detail="Product image not found") from exc
    return Response(
        content=data,
        media_type=content_type,
        headers={"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff"},
    )


@api.get("/public/{business_slug}/reservations/availability", tags=["public"])
def public_reservation_availability(
    business_slug: str,
    branch_id: int,
    start_at: datetime,
    party_size: int = Query(ge=1, le=30),
    duration_minutes: int = Query(default=90, ge=15, le=240),
    db: Session = Depends(get_db),
):
    business = db.scalar(select(Business).where(Business.slug == business_slug, Business.status == "active"))
    branch = db.get(Branch, branch_id)
    if not business or not branch or branch.business_id != business.id:
        raise HTTPException(status_code=404, detail="Restaurant branch not found")
    tables = available_tables(db, branch.id, start_at, duration_minutes, party_size)
    return {"available": bool(tables), "suggested_table_ids": [table.id for table in tables[:3]]}


@api.post("/public/{business_slug}/orders", status_code=201, tags=["public"])
async def public_create_order(
    business_slug: str,
    payload: PublicOrderCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    db: Session = Depends(get_db),
):
    business = db.scalar(select(Business).where(Business.slug == business_slug, Business.status == "active"))
    branch = db.get(Branch, payload.branch_id)
    if not business or not branch or branch.business_id != business.id or not branch.active:
        raise HTTPException(status_code=404, detail="Restaurant branch not found")
    if payload.fulfillment == "delivery" and not branch.delivery_enabled:
        raise HTTPException(status_code=409, detail="Delivery is not enabled for this branch")
    if payload.fulfillment == "takeaway" and not branch.takeaway_enabled:
        raise HTTPException(status_code=409, detail="Takeaway is not enabled for this branch")
    if payload.fulfillment == "delivery" and not payload.delivery_address:
        raise HTTPException(status_code=422, detail="Delivery address is required")
    if any(item.product_id is None for item in payload.items):
        raise HTTPException(status_code=422, detail="Public orders only accept catalog products")
    requested_product_ids = {item.product_id for item in payload.items if item.product_id is not None}
    requested_products = db.scalars(
        select(Product).where(
            Product.branch_id == branch.id,
            Product.id.in_(requested_product_ids),
        )
    ).all()
    if len(requested_products) != len(requested_product_ids):
        raise HTTPException(status_code=404, detail="One or more products were not found")
    required_channel = "digital_delivery" if payload.fulfillment == "delivery" else "digital_takeaway"
    blocked_products = [
        product.name
        for product in requested_products
        if required_channel not in (product.service_channels or [])
    ]
    if blocked_products:
        raise HTTPException(
            status_code=409,
            detail=f"Products unavailable for this service: {', '.join(blocked_products)}",
        )
    scope = f"public-order:{business.id}:{branch.id}"
    existing = get_idempotent_response(db, scope, idempotency_key, business.id)
    if existing:
        return existing
    system_user = AuthContext("public-store", "owner", business.id, branch.id)
    order = create_order(
        db,
        system_user,
        OrderCreate(
            branch_id=branch.id,
            channel=payload.fulfillment,
            source="public_store",
            customer_name=payload.customer_name,
            customer_phone=payload.customer_phone,
            delivery_address=payload.delivery_address,
            delivery_fee=branch.delivery_fee if payload.fulfillment == "delivery" else Decimal("0"),
            notes=payload.notes,
            items=payload.items,
        ),
    )
    order.status = "pending_confirmation"
    db.flush()
    result = serialize_order(order)
    save_idempotent_response(db, scope, idempotency_key, business.id, result)
    db.commit()
    result = serialize_order(load_order(db, order.id))
    await hub.broadcast(branch.id, "order.created", result)
    return result


@api.post("/public/{business_slug}/reservations", status_code=201, tags=["public"])
async def public_create_reservation(
    business_slug: str,
    payload: PublicReservationCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    db: Session = Depends(get_db),
):
    business = db.scalar(select(Business).where(Business.slug == business_slug, Business.status == "active"))
    branch = db.get(Branch, payload.branch_id)
    if not business or not branch or branch.business_id != business.id:
        raise HTTPException(status_code=404, detail="Restaurant branch not found")
    scope = f"public-reservation:{business.id}:{branch.id}"
    existing = get_idempotent_response(db, scope, idempotency_key, business.id)
    if existing:
        return existing
    candidates = available_tables(db, branch.id, payload.start_at, 90, payload.party_size)
    if not candidates:
        raise HTTPException(status_code=409, detail="No tables available for the requested time")
    system_user = AuthContext("public-reservation", "owner", business.id, branch.id)
    reservation = create_reservation(
        db,
        system_user,
        ReservationCreate(
            branch_id=branch.id,
            customer_name=payload.customer_name,
            customer_phone=payload.customer_phone,
            party_size=payload.party_size,
            start_at=payload.start_at,
            table_ids=[candidates[0].id],
            source="public_portal",
            notes=payload.notes,
        ),
    )
    result = serialize_reservation(db, reservation)
    save_idempotent_response(db, scope, idempotency_key, business.id, result)
    db.commit()
    await hub.broadcast(branch.id, "reservation.created", result)
    return result


def integration_user_for_branch(db: Session, branch_id: int) -> tuple[AuthContext, Branch]:
    branch = db.get(Branch, branch_id)
    if not branch or not branch.active:
        raise HTTPException(status_code=404, detail="Branch not found")
    require_active_scope(db, branch.business_id, branch.id)
    return AuthContext("integration", "owner", branch.business_id, branch.id), branch


def integration_branch_from_auth(
    db: Session,
    integration: IntegrationAuthContext,
    requested_branch_id: int | None = None,
) -> tuple[AuthContext, Branch]:
    if integration.branch_id is not None:
        if requested_branch_id is not None and requested_branch_id != integration.branch_id:
            raise HTTPException(status_code=403, detail="Integration credential cannot access another branch")
        requested_branch_id = integration.branch_id
    if requested_branch_id is None:
        raise HTTPException(status_code=422, detail="branch_id is required for legacy integration tokens")
    user, branch = integration_user_for_branch(db, requested_branch_id)
    if integration.business_id is not None and branch.business_id != integration.business_id:
        raise HTTPException(status_code=403, detail="Integration credential cannot access another business")
    return user, branch


def ensure_integration_order_scope(integration: IntegrationAuthContext, order: Order) -> None:
    if integration.business_id is not None and integration.business_id != order.business_id:
        raise HTTPException(status_code=403, detail="Integration credential cannot access another business")
    if integration.branch_id is not None and integration.branch_id != order.branch_id:
        raise HTTPException(status_code=403, detail="Integration credential cannot access another branch")


@api.get("/integrations/context", tags=["integrations"], response_model=RestaurantContext, response_model_exclude_unset=True)
def integration_context(
    response: Response,
    branch_id: int | None = None,
    integration: IntegrationAuthContext = Depends(require_integration_scope("menu:read")),
    db: Session = Depends(get_db),
):
    _, branch = integration_branch_from_auth(db, integration, branch_id)
    business = db.get(Business, branch.business_id)
    branch_payload = serialize_branch(branch)
    response.headers["Cache-Control"] = "private, no-store"
    return {
        **agent_context(db, branch, restaurant_agent=integration.profile == "restaurant_agent"),
        "business": {
            "id": business.id,
            "slug": business.slug,
            "name": business.name,
            "currency": business.currency,
            "timezone": business.timezone,
            "phone": business.phone,
        },
        "branch": {
            **branch_payload,
            "yape_qr_configured": bool(branch.yape_qr_storage_path),
            "menu_card_configured": bool(branch.menu_card_storage_path),
            "agent_name": branch.agent_name,
            "menu_images": [{"id": image["id"], "url": f"/api/v1/integrations/context/menu-cards/{image['id']}"} for image in menu_images(branch)],
            "menu_pdf": {
                "filename": menu_pdf_filename(branch.agent_menu_pdf["filename"]),
                "size_bytes": branch.agent_menu_pdf["size_bytes"],
                "url": "/api/v1/integrations/context/menu-card?prefer_pdf=true",
            } if branch.agent_menu_pdf else None,
            "yape_qr_url": (
                f"/api/v1/public/{business.slug}/{branch.slug}/yape-qr"
                if branch.yape_qr_storage_path
                else None
            ),
        },
    }


@api.get("/integrations/context/yape-qr", tags=["integrations"])
async def integration_yape_qr(
    branch_id: int | None = None,
    format: str | None = Query(default=None, pattern="^whatsapp_cloud$"),
    expected_revision: str | None = Query(default=None, min_length=64, max_length=64, pattern="^[a-f0-9]{64}$"),
    integration: IntegrationAuthContext = Depends(require_integration_scope("menu:read")),
    db: Session = Depends(get_db),
):
    _, branch = integration_branch_from_auth(db, integration, branch_id)
    if expected_revision is not None:
        from .agent_context import yape_revision
        if yape_revision(branch) != expected_revision:
            raise CodedHTTPException(409, "Yape payment instructions changed; refresh them before sending the QR", "YAPE_CONFIGURATION_STALE")
    if not branch.yape_qr_storage_path:
        raise HTTPException(status_code=404, detail="Yape QR is not configured")
    try:
        data, content_type = await load_private_file(branch.yape_qr_storage_path)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Yape QR image not found") from exc
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            raise HTTPException(status_code=404, detail="Yape QR image not found") from exc
        raise HTTPException(status_code=503, detail="Yape QR storage is temporarily unavailable") from exc
    except (httpx.HTTPError, OSError) as exc:
        raise HTTPException(status_code=503, detail="Yape QR storage is temporarily unavailable") from exc
    if expected_revision is not None:
        # Storage is awaited: configuration may change while the image downloads.
        # Re-read instead of combining a stale image with newer public instructions.
        db.refresh(branch)
        if yape_revision(branch) != expected_revision:
            raise CodedHTTPException(409, "Yape payment instructions changed; refresh them before sending the QR", "YAPE_CONFIGURATION_STALE")
    if format == "whatsapp_cloud":
        from .agent_media import whatsapp_cloud_image
        data, content_type = whatsapp_cloud_image(data, content_type)
    return Response(content=data, media_type=content_type, headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@api.get("/integrations/context/menu-card", tags=["integrations"])
async def integration_menu_card(
    branch_id: int | None = None,
    format: str | None = Query(default=None, pattern="^whatsapp_cloud$"),
    prefer_pdf: bool = False,
    integration: IntegrationAuthContext = Depends(require_integration_scope("menu:read")),
    db: Session = Depends(get_db),
):
    _, branch = integration_branch_from_auth(db, integration, branch_id)
    if prefer_pdf and branch.agent_menu_pdf:
        try:
            data, _ = await load_private_file(branch.agent_menu_pdf["path"])
        except (FileNotFoundError, httpx.HTTPError) as exc:
            raise HTTPException(status_code=404, detail="No se encontró el PDF de la carta") from exc
        filename = quote(menu_pdf_filename(branch.agent_menu_pdf["filename"]), safe="")
        return Response(content=data, media_type="application/pdf", headers={
            "Content-Disposition": f'attachment; filename="carta.pdf"; filename*=UTF-8\'\'{filename}',
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        })
    if not branch.menu_card_storage_path:
        raise HTTPException(status_code=404, detail="La carta no está configurada")
    try:
        data, content_type = await load_private_file(branch.menu_card_storage_path)
    except (FileNotFoundError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=404, detail="No se encontró la imagen de la carta") from exc
    # The QR transport consumes this route too: agent images must be PNG/JPEG.
    if format == "whatsapp_cloud" or integration.profile == "restaurant_agent":
        from .agent_media import whatsapp_cloud_image
        data, content_type = whatsapp_cloud_image(data, content_type)
    return Response(content=data, media_type=content_type, headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@api.get("/public/{business_slug}/{branch_slug}/yape-qr", tags=["public"])
async def public_branch_yape_qr(
    business_slug: str,
    branch_slug: str,
    db: Session = Depends(get_db),
):
    business = db.scalar(
        select(Business).where(Business.slug == business_slug, Business.status == "active")
    )
    if not business:
        raise HTTPException(status_code=404, detail="Business not found")
    branch = db.scalar(
        select(Branch).where(
            Branch.business_id == business.id,
            Branch.slug == branch_slug,
            Branch.active.is_(True),
        )
    )
    if not branch or not branch.yape_qr_storage_path:
        raise HTTPException(status_code=404, detail="Yape QR is not configured")
    try:
        data, content_type = await load_private_file(branch.yape_qr_storage_path)
    except (FileNotFoundError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=404, detail="Yape QR image not found") from exc
    return Response(
        content=data,
        media_type=content_type,
        headers={"Cache-Control": "public, max-age=300"},
    )


@api.get("/integrations/context/inventory", tags=["integrations"])
def integration_inventory(
    branch_id: int | None = None,
    integration: IntegrationAuthContext = Depends(require_integration_scope("inventory:read")),
    db: Session = Depends(get_db),
):
    _, branch = integration_branch_from_auth(db, integration, branch_id)
    inventory = list(
        db.scalars(select(InventoryItem).where(InventoryItem.branch_id == branch.id).order_by(InventoryItem.name))
    )
    products = list(
        db.scalars(select(Product).where(Product.branch_id == branch.id).order_by(Product.name))
    )
    return {
        "branch_id": branch.id,
        "inventory": [serialize_inventory(item) for item in inventory],
        "product_capacity": [
            {"product_id": product.id, "name": product.name, **product_capacity(db, product)}
            for product in products
        ],
    }


@api.post("/integrations/inventory/{item_id}/adjust", tags=["integrations"])
async def integration_adjust_inventory(
    item_id: int,
    payload: StockAdjustment,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    integration: IntegrationAuthContext = Depends(require_integration_scope("inventory:write")),
    db: Session = Depends(get_db),
):
    if not idempotency_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key is required")
    item = db.scalar(select(InventoryItem).where(InventoryItem.id == item_id).with_for_update())
    if not item:
        raise HTTPException(status_code=404, detail="Inventory item not found")
    integration_branch_from_auth(db, integration, item.branch_id)
    scope = f"integration-inventory-adjust:{item.id}"
    existing = get_idempotent_response(db, scope, idempotency_key, item.business_id)
    if existing:
        return existing
    assert_version(item.version, payload.expected_version)
    next_quantity = Decimal(str(item.quantity)) + payload.quantity_delta
    if next_quantity < 0:
        raise HTTPException(status_code=409, detail="Inventory adjustment cannot make stock negative")
    item.quantity = next_quantity
    item.version += 1
    db.add(
        StockMovement(
            business_id=item.business_id,
            branch_id=item.branch_id,
            inventory_item_id=item.id,
            movement_type=payload.movement_type,
            quantity_delta=payload.quantity_delta,
            balance_after=item.quantity,
            reference_type="integration",
            reference_id=str(integration.credential_id or "legacy"),
            note=payload.note,
            created_by=f"integration:{integration.credential_id or 'legacy'}",
        )
    )
    result = serialize_inventory(item)
    save_idempotent_response(db, scope, idempotency_key, item.business_id, result)
    db.commit()
    await hub.broadcast(item.branch_id, "inventory.updated", result)
    return result


@api.get("/integrations/context/tables", tags=["integrations"])
def integration_tables(
    start_at: datetime,
    party_size: int = Query(ge=1, le=100),
    duration_minutes: int = 90,
    branch_id: int | None = None,
    integration: IntegrationAuthContext = Depends(require_integration_scope("reservations:write")),
    db: Session = Depends(get_db),
):
    _, branch = integration_branch_from_auth(db, integration, branch_id)
    tables = available_tables(db, branch.id, start_at, duration_minutes, party_size)
    return {"available": bool(tables), "tables": [serialize_table(table) for table in tables]}


@api.get(
    "/integrations/context/menu",
    tags=["integrations"],
)
def integration_menu(
    branch_id: int | None = None,
    integration: IntegrationAuthContext = Depends(require_integration_scope("menu:read")),
    db: Session = Depends(get_db),
):
    _, branch = integration_branch_from_auth(db, integration, branch_id)
    return {
        "business_id": branch.business_id,
        **serialize_catalog(db, branch, available_only=True, digital_only=True),
    }


@api.patch("/integrations/context/menu/{product_id}/availability", tags=["integrations"])
async def integration_product_availability(
    product_id: int,
    payload: ProductAvailabilityUpdate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    integration: IntegrationAuthContext = Depends(require_integration_scope("inventory:write")),
    db: Session = Depends(get_db),
):
    if not idempotency_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key is required")
    _, branch = integration_branch_from_auth(db, integration, None)
    product = db.scalar(
        select(Product).where(Product.id == product_id, Product.branch_id == branch.id).with_for_update()
    )
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    scope = f"integration-product-availability:{branch.id}:{product.id}"
    existing = get_idempotent_response(db, scope, idempotency_key, branch.business_id)
    if existing:
        return existing
    previous = product.available
    set_product_availability(db, product, payload.available)
    result = {
        "id": product.id,
        "branch_id": product.branch_id,
        "name": product.name,
        "available": product.available,
    }
    audit(
        db,
        None,
        "integration.product_availability_changed",
        "product",
        product.id,
        product.business_id,
        {
            "previous": previous,
            "available": product.available,
            "integration_credential_id": integration.credential_id,
        },
    )
    save_idempotent_response(db, scope, idempotency_key, product.business_id, result)
    db.commit()
    await hub.broadcast(product.branch_id, "catalog.availability_updated", result)
    return result


@api.get(
    "/integrations/context/availability",
    tags=["integrations"],
)
def integration_availability(
    start_at: datetime,
    party_size: int = Query(ge=1, le=100),
    duration_minutes: int = 90,
    branch_id: int | None = None,
    integration: IntegrationAuthContext = Depends(require_integration_scope("reservations:write")),
    db: Session = Depends(get_db),
):
    _, branch = integration_branch_from_auth(db, integration, branch_id)
    tables = available_tables(db, branch.id, start_at, duration_minutes, party_size)
    return {"available": bool(tables), "tables": [serialize_table(table) for table in tables]}


@api.post(
    "/integrations/orders/draft",
    status_code=201,
    tags=["integrations"],
)
async def integration_create_order(
    payload: OrderCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    integration: IntegrationAuthContext = Depends(require_integration_scope("orders:write")),
    db: Session = Depends(get_db),
):
    if not idempotency_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key is required")
    user, branch = integration_branch_from_auth(db, integration, payload.branch_id)
    from .agent_checkout import fingerprint
    scope = f"integration-order:{branch.id}"
    received_digest = fingerprint(payload.model_dump())
    existing = get_idempotent_response(db, scope, idempotency_key, branch.business_id)
    if integration.profile == "restaurant_agent":
        from .agent_runtime_api import normalize_sender
        if (payload.discount or payload.table_id is not None or payload.customer_id is not None
                or payload.channel not in {"counter", "takeaway", "delivery"}
                or payload.payment_method not in {"cash", "yape"}
                or not payload.items or payload.quoted_total is None
                or any(not line.product_id or line.unit_price is not None for line in payload.items)):
            raise HTTPException(422, "A complete catalog order with server pricing is required")
        if not payload.whatsapp_chat_id or normalize_sender(payload.whatsapp_chat_id) != integration.sender:
            raise HTTPException(403, "Order sender must match the authenticated conversation")
        if existing and existing.get("received_digest") is not None:
            if existing["received_digest"] != received_digest:
                raise HTTPException(409, "Idempotency key already used with other data")
            return existing["result"]
        if integration.verified_phone:
            if not payload.customer_phone or normalize_sender(payload.customer_phone) != integration.verified_phone:
                raise HTTPException(403, "Customer phone must match the authenticated conversation")
        elif not integration.sender.endswith("@lid") or payload.customer_phone is not None:
            # A transport-authenticated WhatsApp LID is an identity in its own
            # right. Keep an unavailable phone null; never infer it from a LID
            # or trust a number supplied in conversation text/model arguments.
            raise CodedHTTPException(409, "The transport must verify any supplied customer phone before checkout", "TRANSPORT_PHONE_REQUIRED")
        if not existing:
            # Delivery pricing also evaluates schedules. Verify the agent's
            # explicit service contract first, including invalid timezones.
            from .agent_service import require_agent_service
            require_agent_service(db, branch)
        if payload.channel not in agent_context(db, branch, restaurant_agent=True)["capabilities"]["order_modes"]:
            raise HTTPException(409, "Service is not enabled for restaurant messaging")
        profile = integration.contact_display_name
        from .models import AgentConversation
        conversation = db.get(AgentConversation, integration.conversation_id)
        identity = (conversation.state or {}).get("_operation_identity") if conversation else None
        if identity and identity.get("idempotency_key") == idempotency_key:
            if identity.get("body_digest") != received_digest:
                raise HTTPException(409, "Pending operation body changed")
            profile = identity.get("contact_display_name")
        if payload.customer_name is not None and payload.customer_name != profile:
            raise HTTPException(403, "Customer name must match the authenticated channel profile")
        payload.customer_name = profile
        if payload.delivery_quote_id:
            from .models import DeliveryQuote
            quote = db.scalar(select(DeliveryQuote).where(DeliveryQuote.id == payload.delivery_quote_id,
                DeliveryQuote.business_id == branch.business_id, DeliveryQuote.branch_id == branch.id))
            if not quote or (quote.input_snapshot or {}).get("context") != "agent_checkout" or (quote.input_snapshot or {}).get("sender") != integration.sender:
                raise CodedHTTPException(409, "Quote this checkout destination in the current conversation", "DELIVERY_QUOTE_CONTEXT_MISMATCH")
            from .agent_delivery import POLICY_VERSION
            if (quote.input_snapshot or {}).get("agent_policy_version") != POLICY_VERSION:
                raise CodedHTTPException(409, "Delivery policy changed; request a new quote", "DELIVERY_CONFIGURATION_STALE")
        if payload.channel == "delivery" and not payload.delivery_quote_id:
            delivery = agent_context(db, branch, restaurant_agent=True)["delivery"]
            from .agent_checkout import preview_items
            estimated = preview_items(db, branch, payload.channel, payload.items, payload.payment_method)
            if estimated.subtotal < money(delivery["minimum_order_amount"]):
                raise CodedHTTPException(409, "Delivery minimum purchase not reached", "DELIVERY_MINIMUM_REQUIRED")
            if delivery["configured_mode"] in {"distance", "bands", "neighborhoods"}:
                raise CodedHTTPException(409, "Quote the delivery destination before checkout", "DELIVERY_QUOTE_REQUIRED")
            if delivery["mode"] == "quote":
                if not payload.allow_pending_delivery_quote or money(payload.delivery_fee):
                    raise CodedHTTPException(422, "Delivery requires a pending staff quotation", "DELIVERY_FEE_PENDING")
            else:
                fee = money(delivery["fee"])
                if delivery["free_delivery_threshold"] is not None and estimated.subtotal >= money(delivery["free_delivery_threshold"]):
                    fee = Decimal(0)
                if payload.allow_pending_delivery_quote or money(payload.delivery_fee) != fee:
                    raise CodedHTTPException(409, "Confirm the configured delivery fee", "DELIVERY_QUOTE_CHANGED")
        payload = payload.model_copy(update={"source": "whatsapp_agent"})
    request_digest = fingerprint(payload.model_dump())
    if existing:
        if integration.profile == "restaurant_agent":
            if existing.get("request_digest") != request_digest:
                raise HTTPException(409, "Idempotency key already used with other data")
            return existing["result"]
        return existing
    # New agent orders must obey the active POS schedule even for legacy branches
    # without BranchSettings. Exact retries above reconcile existing operations.
    if integration.profile == "restaurant_agent":
        from .agent_service import require_agent_service
        require_agent_service(db, branch)
    requested_source = (payload.source or "").strip().lower()
    from .integration_order_validation import validate_integration_fulfillment
    validate_integration_fulfillment(payload)
    source = requested_source if requested_source in {"agent", "n8n", "whatsapp", "whatsapp_agent"} else "integration"
    payload = payload.model_copy(update={"source": source})
    order = create_order(db, user, payload)
    db.flush()
    result = serialize_order(order)
    save_idempotent_response(db, scope, idempotency_key, order.business_id,
        {"request_digest": request_digest, "received_digest": received_digest, "result": result}
        if integration.profile == "restaurant_agent" else result)
    db.commit()
    await hub.broadcast(order.branch_id, "order.created", result)
    return result


@api.patch(
    "/integrations/orders/{order_id}",
    tags=["integrations"],
)
async def integration_patch_order(
    order_id: int,
    payload: OrderPatch,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    integration: IntegrationAuthContext = Depends(require_integration_scope("orders:write")),
    db: Session = Depends(get_db),
):
    if not idempotency_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key is required")
    order = load_order(db, order_id, for_update=True)
    ensure_integration_order_scope(integration, order)
    scope = f"integration-order-patch:{order_id}"
    if order.status not in {"draft", "pending_confirmation"} or order.submitted_at:
        reject_agent_order_change()
    existing = get_idempotent_response(db, scope, idempotency_key, order.business_id)
    if existing:
        return existing
    user = AuthContext("integration", "owner", order.business_id, order.branch_id)
    assert_version(order.version, payload.expected_version)
    if "table_id" in payload.model_fields_set and order.status in {"cancelled", "closed", "delivered"}:
        raise CodedHTTPException(409, "The table assignment is locked", "ORDER_TABLE_ASSIGNMENT_LOCKED")
    ensure_no_open_payment_evidence(db, order, "editing the order")
    if order.created_by == "integration" and order.source in {"pos", "manual"}:
        order.source = "integration"
    changes = payload.model_dump(exclude_unset=True, exclude={"expected_version"})
    changed_tables = (
        apply_order_table_assignment(db, order, changes.pop("table_id"))
        if "table_id" in changes
        else []
    )
    replacement_items = changes.pop("items", None)
    if replacement_items is not None:
        if order.status not in {"draft", "pending_confirmation"}:
            raise HTTPException(
                status_code=409,
                detail="Items can only be replaced before the order is confirmed",
            )
        order.items.clear()
        for line in payload.items or []:
            order.items.append(
                build_order_item(
                    db,
                    order.business_id,
                    order.branch_id,
                    line,
                    order.channel,
                    "integration",
                )
            )
    for key, value in changes.items():
        setattr(order, key, value)
    if order.channel == "delivery" and order.source in AGENT_SOURCES:
        from .integration_order_validation import validate_delivery_destination
        validate_delivery_destination(order.delivery_address)
    recalculate_order(db, order)
    order.version += 1
    audit(db, user, "integration.order_updated", "order", order.id, order.business_id)
    db.flush()
    result = serialize_order(order)
    save_idempotent_response(db, scope, idempotency_key, order.business_id, result)
    db.commit()
    for table in changed_tables:
        await hub.broadcast(table.branch_id, "table.updated", serialize_table(table))
    await hub.broadcast(order.branch_id, "order.updated", result)
    return result


@api.post(
    "/integrations/orders/{order_id}/confirm",
    tags=["integrations"],
)
async def integration_confirm_order(
    order_id: int,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    integration: IntegrationAuthContext = Depends(require_integration_scope("orders:write")),
    db: Session = Depends(get_db),
):
    if not idempotency_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key is required")
    order = load_order(db, order_id, for_update=True)
    ensure_integration_order_scope(integration, order)
    user = AuthContext("integration", "owner", order.business_id, order.branch_id)
    scope = f"integration-confirm:{order.id}"
    existing = get_idempotent_response(db, scope, idempotency_key, order.business_id)
    if existing:
        return existing
    if order.status not in {"draft", "pending_confirmation"} or order.submitted_at:
        reject_agent_order_change()
    if order.payment_method == "yape":
        raise CodedHTTPException(409, "Yape requires receipt review before preparation", "PAYMENT_APPROVAL_REQUIRED")
    confirm_order(db, user, order)
    tickets = send_order_to_kitchen(db, user, order)
    db.flush()
    result = {"order": serialize_order(order), "tickets": [serialize_ticket(ticket, order=order) for ticket in tickets]}
    save_idempotent_response(db, scope, idempotency_key, order.business_id, result)
    db.commit()
    await hub.broadcast(order.branch_id, "kitchen.ticket_created", result)
    return result


@api.post("/integrations/orders/{order_id}/cash-confirm", tags=["integrations"])
async def integration_cash_confirm_order(
    order_id: int,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    integration: IntegrationAuthContext = Depends(require_integration_scope("orders:write")),
    db: Session = Depends(get_db),
):
    if not idempotency_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key is required")
    order = load_order(db, order_id, for_update=True)
    ensure_integration_order_scope(integration, order)
    if integration.profile == "restaurant_agent" and order.payment_method != "cash":
        raise HTTPException(409, "A registered payment method cannot be replaced by the agent")
    scope = f"integration-cash-confirm:{order.id}"
    existing = get_idempotent_response(db, scope, idempotency_key, order.business_id)
    if existing:
        return existing
    if order.status not in {"draft", "pending_confirmation"} or order.submitted_at:
        reject_agent_order_change()
    user = AuthContext("integration", "owner", order.business_id, order.branch_id)
    order.payment_method = "cash"
    order.payment_status = "pending"
    order.submitted_at = order.submitted_at or utcnow()
    confirm_order(db, user, order)
    tickets = send_order_to_kitchen(db, user, order)
    event = create_integration_event(
        db,
        order,
        "order.cash_confirmed",
        {"payment_status": order.payment_status, "status": order.status},
    )
    result = {
        "order": serialize_order(order),
        "tickets": [serialize_ticket(ticket, order=order) for ticket in tickets],
        "event_id": event.id,
    }
    save_idempotent_response(db, scope, idempotency_key, order.business_id, result)
    db.commit()
    await hub.broadcast(order.branch_id, "kitchen.ticket_created", result)
    return result


@api.post("/integrations/orders/{order_id}/request-human", tags=["integrations"])
async def integration_request_human(
    order_id: int,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    reason: str = Query(default="customer_requested_human", max_length=240),
    integration: IntegrationAuthContext = Depends(require_integration_scope("orders:write")),
    db: Session = Depends(get_db),
):
    if not idempotency_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key is required")
    order = load_order(db, order_id, for_update=True)
    ensure_integration_order_scope(integration, order)
    scope = f"integration-human-request:{order.id}"
    from .agent_checkout import is_order_change_request
    if is_order_change_request(reason):
        reject_agent_order_change()
    existing = get_idempotent_response(db, scope, idempotency_key, order.business_id)
    if existing:
        return existing
    event = create_integration_event(db, order, "human.requested", {"reason": reason})
    result = {"event_id": event.id, "order_id": order.id, "status": "queued"}
    save_idempotent_response(db, scope, idempotency_key, order.business_id, result)
    db.commit()
    await hub.broadcast(order.branch_id, "human.requested", result)
    return result


@api.post(
    "/integrations/orders/{order_id}/payment-evidence",
    status_code=201,
    tags=["integrations"],
)
async def integration_upload_payment_evidence(
    order_id: int,
    file: UploadFile = File(...),
    provider: str = Form(default="yape"),
    amount_detected: Decimal | None = Form(default=None),
    operation_number: str | None = Form(default=None),
    security_code: str | None = Form(default=None),
    occurred_at: datetime | None = Form(default=None),
    recipient: str | None = Form(default=None),
    looks_like_payment_receipt: bool | None = Form(default=None),
    analysis_warnings: str | None = Form(default=None),
    whatsapp_message_id: str | None = Form(default=None),
    payment_request_id: str | None = Form(default=None),
    sender: str | None = Form(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    integration: IntegrationAuthContext = Depends(require_integration_scope("payments:write")),
    db: Session = Depends(get_db),
):
    if not idempotency_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key is required")
    if provider.lower() not in {"yape", "plin"}:
        raise HTTPException(status_code=422, detail="provider must be yape or plin")
    if security_code is not None and (len(security_code) != 3 or not security_code.isascii() or not security_code.isdigit()):
        raise HTTPException(status_code=422, detail="security_code must contain exactly three digits")
    order = load_order(db, order_id, for_update=True)
    ensure_integration_order_scope(integration, order)
    target = payment_request(db, order, payment_request_id) if payment_request_id else None
    initial_agent_receipt = target is None and order.source in AGENT_SOURCES
    if target or sender or initial_agent_receipt:
        from .agent_checkout import assert_sender
        assert_sender(order, sender)
    initial_receipt_amount = None
    if initial_agent_receipt:
        if order.payment_method != "yape" or provider.lower() != "yape":
            raise CodedHTTPException(409, "This order is not awaiting a Yape receipt", "PAYMENT_METHOD_NOT_YAPE")
        if looks_like_payment_receipt is not True:
            raise CodedHTTPException(422, "Classify the image as a payment receipt before upload", "PAYMENT_RECEIPT_REQUIRED")
        if not whatsapp_message_id or not whatsapp_message_id.strip():
            raise CodedHTTPException(422, "WhatsApp message ID is required", "WHATSAPP_MESSAGE_ID_REQUIRED")
    data = await file.read(10 * 1024 * 1024 + 1)
    if len(data) > 10 * 1024 * 1024:
        raise HTTPException(413, "Payment evidence exceeds 10 MB")
    from .agent_checkout import fingerprint
    upload_digest = fingerprint({"request": payment_request_id, "sha256": hashlib.sha256(data).hexdigest(),
        "provider": provider, "amount": amount_detected, "operation": operation_number, "code": security_code,
        "occurred_at": occurred_at, "recipient": recipient, "message": whatsapp_message_id, "sender": sender,
        "looks_like_receipt": looks_like_payment_receipt, "warnings": analysis_warnings})
    scope = f"integration-evidence-upload:{order.id}"
    existing = get_idempotent_response(db, scope, idempotency_key, order.business_id)
    if existing:
        if existing.get("request_fingerprint") and existing["request_fingerprint"] != upload_digest:
            raise HTTPException(409, "Idempotency key belongs to another receipt")
        if initial_agent_receipt and existing.get("evidence", {}).get("id"):
            from .agent_original_payment import require_current_original_evidence
            stored_evidence = db.get(PaymentEvidence, existing["evidence"]["id"])
            if stored_evidence is not None:
                require_current_original_evidence(order, stored_evidence)
        return existing
    delivery_during_dispatch = bool(target and target.purpose == "delivery" and order.channel == "delivery")
    if order.status in {"cancelled", "closed", "delivered"} or (order.status == "dispatched" and not (initial_agent_receipt or delivery_during_dispatch)):
        raise CodedHTTPException(409, "Order no longer accepts an integration receipt", "ORDER_ITEMS_LOCKED")
    if initial_agent_receipt and order.status == "dispatched":
        # A dispatched order can receive its original unpaid Yape receipt, but
        # accepting it without any real kitchen history would let approval
        # attempt a new kitchen release in an inconsistent delivery state.
        history = db.scalar(select(KitchenTicket.id).where(KitchenTicket.order_id == order.id,
            KitchenTicket.business_id == order.business_id, KitchenTicket.branch_id == order.branch_id).limit(1))
        if history is None:
            raise CodedHTTPException(409, "The dispatched order has no verifiable kitchen history; ask the manager to reconcile it", "KITCHEN_HISTORY_UNVERIFIABLE")
    if target:
        ensure_request_upload(db, order, target)
    else:
        ensure_payment_evidence_upload_allowed(db, order)
        if initial_agent_receipt:
            from .agent_original_payment import original_payment_amount
            initial_receipt_amount = original_payment_amount(db, order)
    content_type = file.content_type or "application/octet-stream"
    if not content_type.startswith("image/"):
        raise HTTPException(status_code=422, detail="A real payment evidence image is required")
    if not data:
        raise HTTPException(status_code=422, detail="Payment evidence image is empty")
    if len(data) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Payment evidence exceeds 10 MB")
    image_sha256 = hashlib.sha256(data).hexdigest()
    duplicate_image = db.scalar(
        select(PaymentEvidence).where(
            PaymentEvidence.business_id == order.business_id,
            PaymentEvidence.image_sha256 == image_sha256,
        )
    )
    if duplicate_image:
        raise HTTPException(status_code=409, detail="This payment evidence image was already used")
    # Integration hints are review data. Model dispatch belongs to the native
    # agent coordinator; receiving an image never approves or releases payment.
    # The direct POS upload retains its own analyzer and configuration.
    analysis = {
        "available": False,
        "reason": "integration_secondary_analysis_disabled",
        "metadata_source": "integration_workflow_hints",
        "requires_human_review": True,
    }
    if initial_agent_receipt and analysis.get("available") is True and analysis.get("looks_like_payment_receipt") is not True:
        raise CodedHTTPException(422, "The image could not be confirmed as a payment receipt", "PAYMENT_RECEIPT_REQUIRED")
    supplied_warnings: list[str] = []
    if analysis_warnings:
        try:
            decoded_warnings = json.loads(analysis_warnings)
            if isinstance(decoded_warnings, list):
                supplied_warnings = [
                    str(item).strip()[:240]
                    for item in decoded_warnings
                    if str(item).strip()
                ][:10]
        except json.JSONDecodeError:
            supplied_warnings = [str(analysis_warnings).strip()[:240]]
    detection_flags = [
        flag
        for flag in (
            looks_like_payment_receipt,
            analysis.get("looks_like_payment_receipt"),
        )
        if isinstance(flag, bool)
    ]
    receipt_detected = all(detection_flags) if detection_flags else True
    if initial_agent_receipt and not receipt_detected:
        raise CodedHTTPException(422, "The image is not a payment receipt", "PAYMENT_RECEIPT_REQUIRED")
    analysis = {
        **analysis,
        "expected_amount": float(target.amount if target else initial_receipt_amount if initial_agent_receipt else order.total),
        "workflow_looks_like_payment_receipt": looks_like_payment_receipt,
        "receipt_detected": receipt_detected,
    }
    values = evidence_values(
        {
            "provider": provider.lower(),
            "amount_detected": amount_detected,
            "operation_number": operation_number,
            "security_code": security_code,
            "occurred_at": occurred_at,
            "recipient": recipient,
            "whatsapp_message_id": whatsapp_message_id,
        },
        analysis,
    )
    # Preserve image warnings as review data, including genuine-looking receipts.
    # Receiving a receipt never approves its payment.
    values["warnings"] = list(
        dict.fromkeys(
            str(warning).strip()[:240]
            for warning in [*values.get("warnings", []), *supplied_warnings]
            if str(warning).strip()
        )
    )[:10]
    if not receipt_detected:
        values.update(
            {
                "amount_detected": None,
                "operation_number": None,
                "security_code": None,
                "occurred_at": None,
                "recipient": None,
                "confidence": values.get("confidence"),
                "warnings": list(
                    dict.fromkeys(
                        [
                            "La imagen no parece ser un comprobante de pago.",
                            *values.get("warnings", []),
                        ]
                    )
                )[:10],
            }
        )
    storage_path = await store_private_file(data, file.filename or "evidence.png", content_type)
    evidence = PaymentEvidence(
        business_id=order.business_id,
        order_id=order.id,
        payment_request_id=target.id if target else None,
        storage_path=storage_path,
        image_sha256=image_sha256,
        analysis=analysis,
        status="under_review" if receipt_detected else "not_a_receipt",
        rejection_reason=None if receipt_detected else "La imagen no es un comprobante de pago.",
        **values,
    )
    db.add(evidence)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        try:
            await delete_private_file(storage_path)
        except (FileNotFoundError, httpx.HTTPError, OSError):
            pass
        integrity_detail = str(exc.orig).lower()
        if (
            "uq_payment_evidence_one_open_per_order" in integrity_detail
            or "payment_evidence.order_id" in integrity_detail
        ):
            raise CodedHTTPException(
                409,
                "Resolve the current payment evidence before uploading another image",
                "PAYMENT_EVIDENCE_UNDER_REVIEW",
            ) from exc
        raise HTTPException(status_code=409, detail="Payment operation number was already used") from exc
    user = AuthContext("integration", "owner", order.business_id, order.branch_id)
    if target:
        target.status = "under_review" if receipt_detected else "rejected"
        target.version += 1
    else:
        order.payment_method = provider.lower()
    if receipt_detected and not target:
        if order.status in {"draft", "pending_confirmation"}:
            confirm_order(db, user, order)
        order.payment_status = "evidence_received"
    elif not receipt_detected and not target:
        if order.status == "draft":
            order.status = "pending_confirmation"
        order.payment_status = "invalid_evidence"
        invalid_note = (
            "PAGO YAPE PENDIENTE: la imagen recibida no parece ser un comprobante "
            "de pago; no se pudieron extraer monto, numero de operacion ni codigo de seguridad."
        )
        if invalid_note not in (order.notes or ""):
            order.notes = " | ".join(part for part in [order.notes, invalid_note] if part)
    order.submitted_at = order.submitted_at or utcnow()
    order.version += 1
    result = {
        "evidence": serialize_payment_evidence(evidence),
        "order": serialize_order(order),
        "requires_human_review": receipt_detected,
        "receipt_detected": receipt_detected,
        "request_fingerprint": upload_digest,
    }
    save_idempotent_response(db, scope, idempotency_key, order.business_id, result)
    audit(
        db,
        user,
        "integration.payment_evidence.created" if receipt_detected else "integration.payment_evidence.invalid",
        "payment_evidence",
        evidence.id,
        order.business_id,
    )
    db.commit()
    await hub.broadcast(
        order.branch_id,
        "payment_evidence.created" if receipt_detected else "payment_evidence.invalid",
        result,
    )
    return result


@api.get(
    "/integrations/orders/{order_id}/status",
    tags=["integrations"],
)
def integration_order_status(
    order_id: int,
    integration: IntegrationAuthContext = Depends(require_integration_scope("orders:read")),
    db: Session = Depends(get_db),
):
    order = load_order(db, order_id)
    ensure_integration_order_scope(integration, order)
    result = serialize_order(order)
    from .agent_checkout import AGENT_SOURCES
    if order.source in AGENT_SOURCES:
        from .agent_delivery import delivery_fee_notification
        result["delivery_fee_notification"] = delivery_fee_notification(db, order)
    return result


@api.get("/integrations/events", tags=["integrations"])
def integration_events(
    branch_id: int | None = None,
    pending_only: bool = True,
    unclaimed_only: bool = False,
    created_after: datetime | None = None,
    event_types: list[str] | None = Query(default=None, max_length=16),
    limit: int = Query(default=50, ge=1, le=200),
    integration: IntegrationAuthContext = Depends(require_integration_scope("events:read")),
    db: Session = Depends(get_db),
):
    from .agent_event_outbox import event_fingerprint, without_queued_notices
    _, branch = integration_branch_from_auth(db, integration, branch_id)
    statement = (
        select(IntegrationEvent)
        .where(
            IntegrationEvent.branch_id == branch.id,
            IntegrationEvent.available_at <= utcnow(),
        )
        .order_by(IntegrationEvent.created_at)
        .limit(limit)
    )
    if pending_only:
        statement = statement.where(IntegrationEvent.acknowledged_at.is_(None))
    if created_after is not None:
        statement = statement.where(IntegrationEvent.created_at >= created_after)
    if event_types:
        statement = statement.where(IntegrationEvent.event_type.in_(event_types))
    if unclaimed_only:
        statement = without_queued_notices(statement, branch)
    events = list(db.scalars(statement))
    for event in events:
        event.delivery_attempts += 1
    db.commit()
    return [
        {
            "id": event.id,
            "event_type": event.event_type,
            "aggregate_type": event.aggregate_type,
            "aggregate_id": event.aggregate_id,
            "customer_phone": event.customer_phone,
            "whatsapp_chat_id": event.whatsapp_chat_id,
            "payload": event.payload,
            "delivery_attempts": event.delivery_attempts,
            "notice_fingerprint": event_fingerprint(event),
            "created_at": event.created_at,
        }
        for event in events
    ]


@api.post("/integrations/events/{event_id}/ack", tags=["integrations"])
def acknowledge_integration_event(
    event_id: str,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    integration: IntegrationAuthContext = Depends(require_integration_scope("events:read")),
    db: Session = Depends(get_db),
):
    if not idempotency_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key is required")
    event = db.scalar(select(IntegrationEvent).where(IntegrationEvent.id == event_id).with_for_update())
    if not event:
        raise HTTPException(status_code=404, detail="Integration event not found")
    if integration.branch_id is not None and event.branch_id != integration.branch_id:
        raise HTTPException(status_code=403, detail="Integration credential cannot access another branch")
    scope = f"integration-event-ack:{event.id}"
    existing = get_idempotent_response(db, scope, idempotency_key, event.business_id)
    if existing:
        return existing
    event.acknowledged_at = event.acknowledged_at or utcnow()
    event.acknowledged_by = str(integration.credential_id or "legacy-integration")
    result = {"id": event.id, "acknowledged_at": event.acknowledged_at}
    save_idempotent_response(db, scope, idempotency_key, event.business_id, result)
    db.commit()
    return result


@api.post(
    "/integrations/reservations",
    status_code=201,
    tags=["integrations"],
)
async def integration_create_reservation(
    payload: ReservationCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    integration: IntegrationAuthContext = Depends(require_integration_scope("reservations:write")),
    db: Session = Depends(get_db),
):
    if not idempotency_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key is required")
    user, branch = integration_branch_from_auth(db, integration, payload.branch_id)
    scope = f"integration-reservation:{branch.id}"
    existing = get_idempotent_response(db, scope, idempotency_key, branch.business_id)
    if existing:
        return existing
    reservation = create_reservation(db, user, payload)
    db.flush()
    result = serialize_reservation(db, reservation)
    save_idempotent_response(db, scope, idempotency_key, reservation.business_id, result)
    db.commit()
    await hub.broadcast(branch.id, "reservation.created", result)
    return result


@api.post(
    "/integrations/payment-evidence",
    status_code=201,
    tags=["integrations"],
)
async def integration_payment_evidence(
    payload: IntegrationEvidenceCreate,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    integration: IntegrationAuthContext = Depends(require_integration_scope("payments:write")),
    db: Session = Depends(get_db),
):
    raise HTTPException(
        status_code=410,
        detail=(
            "This metadata-only endpoint is disabled. Upload the real image to "
            "/api/v1/integrations/orders/{order_id}/payment-evidence."
        ),
    )
    # Kept below only as migration history for old clients; execution stops above.
    if not idempotency_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key is required")
    order = load_order(db, payload.order_id, for_update=True)
    ensure_integration_order_scope(integration, order)
    scope = f"integration-evidence:{order.id}"
    existing = get_idempotent_response(db, scope, idempotency_key, order.business_id)
    if existing:
        return existing
    values = evidence_values(payload.model_dump(exclude={"order_id", "storage_path"}), {})
    evidence = PaymentEvidence(
        business_id=order.business_id,
        order_id=order.id,
        storage_path=payload.storage_path,
        analysis={},
        **values,
    )
    evidence.status = determine_evidence_status(db, order, values)
    db.add(evidence)
    db.flush()
    order.payment_status = "provisional" if evidence.status == "provisionally_verified" else "evidence_received"
    order.version += 1
    result = {"id": evidence.id, "order_id": order.id, "status": evidence.status}
    save_idempotent_response(db, scope, idempotency_key, order.business_id, result)
    db.commit()
    await hub.broadcast(order.branch_id, "payment_evidence.created", result)
    return result


def allow_legacy_read() -> None:
    if not get_settings().legacy_public_reads_enabled:
        raise HTTPException(status_code=410, detail="Legacy public API is disabled")


@legacy.get("/datos/negocios", tags=["legacy"])
def legacy_businesses(
    integration: IntegrationAuthContext = Depends(require_integration_scope("menu:read")),
    db: Session = Depends(get_db),
):
    allow_legacy_read()
    statement = select(Business)
    if integration.business_id is not None:
        statement = statement.where(Business.id == integration.business_id)
    businesses = list(db.scalars(statement.order_by(Business.id)))
    return [
        {
            "id": business.id,
            "nombre": business.name,
            "contrasena": None,
            "estatus": "Activo" if business.status == "active" else "Suspendido",
            "plan": business.plan,
        }
        for business in businesses
    ]


@legacy.get("/datos/restaurantes_perfiles", tags=["legacy"])
def legacy_profiles(
    integration: IntegrationAuthContext = Depends(require_integration_scope("menu:read")),
    db: Session = Depends(get_db),
):
    allow_legacy_read()
    profiles = []
    business_statement = select(Business)
    if integration.business_id is not None:
        business_statement = business_statement.where(Business.id == integration.business_id)
    for business in db.scalars(business_statement.order_by(Business.id)):
        branches_payload = []
        branch_statement = select(Branch).where(Branch.business_id == business.id)
        if integration.branch_id is not None:
            branch_statement = branch_statement.where(Branch.id == integration.branch_id)
        branches = list(db.scalars(branch_statement.order_by(Branch.id)))
        for branch in branches:
            products = list(db.scalars(select(Product).where(Product.branch_id == branch.id).order_by(Product.sort_order, Product.name)))
            branches_payload.append(
                {
                    "nombre": branch.name,
                    "direccion": branch.address or "",
                    "horario": branch.opening_hours,
                    "pagos": ", ".join(branch.accepted_payment_methods or []),
                    "menu": [
                        {
                            "id": product.id,
                            "nombre": product.name,
                            "precio": float(product.price),
                            "desc": product.description or "",
                            "img": product.image_url or "",
                            "available": product.available,
                        }
                        for product in products
                    ],
                }
            )
        profiles.append(
            {
                "id": business.id,
                "negocio_id": business.id,
                "logo_url": business.logo_url,
                "telefono": business.phone,
                "izipay_shop_id": None,
                "izipay_public": None,
                "sucursales_json": branches_payload,
            }
        )
    return profiles


@legacy.post("/datos/pedidos_draft", tags=["legacy"])
async def legacy_create_draft(
    payload: LegacyDraftCreate,
    integration: IntegrationAuthContext = Depends(require_integration_scope("orders:write")),
    db: Session = Depends(get_db),
):
    branch = None
    business = None
    if integration.branch_id is not None:
        branch_statement = select(Branch).where(
            Branch.id == integration.branch_id,
            Branch.active.is_(True),
        )
        if integration.business_id is not None:
            branch_statement = branch_statement.where(
                Branch.business_id == integration.business_id,
            )
        branch = db.scalar(branch_statement)
        business = db.get(Business, branch.business_id) if branch else None
    elif integration.business_id is not None:
        business = db.get(Business, integration.business_id)
    else:
        if payload.negocio_id:
            business = db.get(Business, payload.negocio_id)
        if not business and payload.negocio_nombre:
            business = db.scalar(
                select(Business).where(
                    func.lower(Business.name) == payload.negocio_nombre.lower(),
                )
            )
        if not business:
            business = db.scalar(
                select(Business).where(Business.slug == payload.tenant_id)
            )
    if not business:
        raise HTTPException(status_code=404, detail="Legacy restaurant was not found")
    if branch is None:
        branch = db.scalar(
            select(Branch)
            .where(
                Branch.business_id == business.id,
                Branch.active.is_(True),
            )
            .order_by(Branch.id)
        )
    if not branch:
        raise HTTPException(status_code=404, detail="Legacy restaurant was not found")
    system_user, branch = integration_branch_from_auth(db, integration, branch.id)
    if payload.message_id:
        existing = db.scalar(
            select(Order)
            .where(
                Order.business_id == business.id,
                Order.external_reference == payload.message_id,
            )
            .options(selectinload(Order.items))
        )
        if existing:
            if existing.branch_id != branch.id:
                raise CodedHTTPException(
                    409,
                    "Message reference is already in use",
                    "LEGACY_MESSAGE_ALREADY_USED",
                )
            return {"mensaje": "Dato guardado con éxito", "dato_guardado": serialize_order(existing)}
    lines = parse_legacy_items(payload.items_json)
    try:
        order = create_order(
            db,
            system_user,
            OrderCreate(
                branch_id=branch.id,
                channel="whatsapp",
                source="whatsapp_agent",
                customer_name=payload.customer_name,
                customer_phone=payload.customer_phone,
                external_reference=payload.message_id,
                notes=payload.notes,
                items=lines,
            ),
            allow_catalog_name_lookup=True,
        )
    except IntegrityError as exc:
        db.rollback()
        raise CodedHTTPException(
            409,
            "Message reference is already in use",
            "LEGACY_MESSAGE_ALREADY_USED",
        ) from exc
    db.commit()
    result = serialize_order(load_order(db, order.id))
    await hub.broadcast(branch.id, "order.created", result)
    return {"mensaje": "Dato guardado con éxito", "dato_guardado": result}


@legacy.get("/datos/pedidos_draft", tags=["legacy"])
def legacy_list_drafts(
    integration: IntegrationAuthContext = Depends(require_integration_scope("orders:read")),
    db: Session = Depends(get_db),
):
    allow_legacy_read()
    filters = [
        Order.source == "whatsapp_agent",
        Order.status.in_(["draft", "pending_confirmation"]),
    ]
    if integration.business_id is not None:
        filters.append(Order.business_id == integration.business_id)
    if integration.branch_id is not None:
        filters.append(Order.branch_id == integration.branch_id)
    orders = list(
        db.scalars(
            select(Order)
            .where(*filters)
            .options(selectinload(Order.items))
            .order_by(Order.created_at.desc())
            .limit(200)
        )
    )
    return [serialize_order(order) for order in orders]


@legacy.api_route(
    "/tablas/{table_name}",
    methods=["GET", "POST", "PUT", "DELETE"],
    tags=["legacy"],
    include_in_schema=False,
)
def disabled_dynamic_tables(table_name: str):
    raise HTTPException(status_code=410, detail="Dynamic table administration was removed for security")


@legacy.api_route(
    "/datos/{table_name}",
    methods=["GET", "POST", "PUT", "DELETE"],
    tags=["legacy"],
    include_in_schema=False,
)
def disabled_dynamic_data(table_name: str):
    raise HTTPException(status_code=410, detail="Generic data access was removed; use /api/v1 domain endpoints")
