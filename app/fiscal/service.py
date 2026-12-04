"""Transactional local fiscal ledger, independent of order/payment mutations."""
from copy import deepcopy
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..auth import AuthContext
from ..errors import CodedHTTPException
from ..models import (CashMovement, CashSession, IdempotencyRecord, Order, OrderPaymentRequest,
                      Payment, PaymentEvidence, Product, utcnow)
from .config import FiscalSettings, PILOT_REGIME, PILOT_RUC
from .security import issuer_credentials
from .models import (FiscalArtifact, FiscalConcept, FiscalDocument, FiscalEvent, FiscalIssuer,
                     FiscalJob, FiscalSeries, FiscalTaxProfile)
from .schemas import DocumentInput, PreviewInput, SettingsInput

CENT = Decimal("0.01")
ZERO = Decimal("0")
TERMINAL = {"accepted", "rejected", "exception"}
# Limited to the reasons exported from APISUNAT's official development generator.
# Other SUNAT reasons need a verified contract before enabling them here.
VERIFIED_NOTE_REASON_CODES = {"07": {"01"}, "08": {"02"}}


def fail(code: str, detail: str, status: int = 409):
    raise CodedHTTPException(status, detail, code)


def money(value) -> Decimal:
    if isinstance(value, float):
        fail("FLOAT_AMOUNT_FORBIDDEN", "El cálculo fiscal requiere importes decimales exactos", 422)
    return Decimal(value or 0).quantize(CENT, rounding=ROUND_HALF_UP)


def amount(value) -> str:
    return format(money(value), ".2f")


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(value) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def issuer_for(db: Session, user: AuthContext, *, lock=False) -> FiscalIssuer | None:
    query = select(FiscalIssuer).where(FiscalIssuer.business_id == user.business_id,
                                     FiscalIssuer.branch_id == user.branch_id)
    return db.scalar(query.with_for_update().execution_options(populate_existing=True) if lock else query)


def allowed_types(issuer: FiscalIssuer) -> list[str]:
    if issuer.environment == "production":
        if issuer.tax_regime == "NRUS":
            return ["03"]
        return ["01", "03"] if issuer.tax_regime in {"RER", "RMT", "GENERAL"} else []
    if issuer.tax_regime == "NRUS":
        return ["03"] if issuer.environment == "development" else ["03", "07", "08"]
    return ["01", "03", "07", "08"] if issuer.tax_regime in {"RER", "RMT", "GENERAL"} else []


def profile_data(issuer: FiscalIssuer) -> dict:
    return {key: (amount(getattr(issuer, key)) if key == "default_tax_rate" else getattr(issuer, key))
            for key in ("environment", "ruc", "legal_name", "address", "establishment_code", "ubigeo", "currency", "tax_regime",
                        "verification_note", "default_affectation", "default_tax_rate", "reduced_rate_verified",
                        "tax_profiles", "version")}


def settings_output(db: Session, user: AuthContext) -> dict:
    issuer = issuer_for(db, user)
    serialized = None
    if issuer:
        serialized = profile_data(issuer) | {"id": issuer.id, "business_id": issuer.business_id,
            "branch_id": issuer.branch_id, "verified_at": issuer.verified_at.isoformat(),
            "series": [{"id": row.id, "document_type": row.document_type, "series": row.series,
                        "last_number": row.last_number, "enabled": row.enabled}
                       for row in db.scalars(select(FiscalSeries).where(FiscalSeries.issuer_id == issuer.id,
                                             FiscalSeries.environment == issuer.environment, FiscalSeries.ruc == issuer.ruc)
                                             .order_by(FiscalSeries.document_type, FiscalSeries.series))]}
    return {"configured": bool(issuer), "issuer": serialized, "production_enabled": False,
            "credential_status": {"configured": False, "environment": None}}


def verify_tax_rate(affectation, rate, reduced_verified, date=None):
    rate = Decimal(str(rate))
    if affectation in {"20", "30"} and rate != 0:
        fail("TAX_CONFIGURATION_INVALID", "Una operación exonerada o inafecta debe tener tasa cero", 422)
    if affectation == "10":
        if rate == Decimal("18"):
            return
        if rate == Decimal("10.5") and reduced_verified and (date or utcnow().astimezone(ZoneInfo("America/Lima")).date()).year == 2026:
            return
        fail("TAX_RATE_NOT_VERIFIED", "La tasa debe ser 18 %, o 10,5 % en 2026 con elegibilidad confirmada", 422)


def verify_commercial_treatment(default_affectation, default_rate, profiles):
    if default_affectation != "10" or any(
        item["affectation"] != "10" or Decimal(str(item["tax_rate"])) != Decimal(str(default_rate))
        for item in profiles.values()
    ):
        fail("FISCAL_TREATMENT_UNSUPPORTED",
             "La emisión admite ventas gravadas con una sola tasa de IGV para los productos y el envío.", 422)


def save_settings(db: Session, user: AuthContext, data: SettingsInput) -> dict:
    settings = FiscalSettings.from_env()
    if settings.commercial:
        if not settings.allows_scope(user.business_id, user.branch_id) or data.environment != "production":
            fail("FISCAL_SCOPE_INVALID", "Revisa la sucursal del perfil fiscal.", 403)
        if data.series:
            fail("FISCAL_SERIES_LINK_REQUIRED", "Edita las series desde Vinculación con APISUNAT.", 422)
    elif data.environment == "production" or settings.production_scope:
        if (not settings.allows_scope(user.business_id, user.branch_id) or data.environment != "production"
                or data.ruc != PILOT_RUC or data.tax_regime != PILOT_REGIME
                or any(item.document_type not in {"01", "03"} for item in data.series)):
            fail("FISCAL_PILOT_SCOPE_MISMATCH", "La configuración no corresponde al emisor del piloto.", 403)
    elif not data.series:
        fail("SERIES_CONFIGURATION_REQUIRED", "Indica una serie para el perfil fiscal.", 422)
    if not data.verification_confirmed:
        fail("TAX_PROFILE_CONFIRMATION_REQUIRED", "Confirma los datos y el régimen con evidencia verificable", 422)
    if not settings.commercial and len(data.verification_note) < 5:
        fail("TAX_PROFILE_NOTE_REQUIRED", "Indica la fuente de verificación (mínimo 5 caracteres).", 422)
    if not settings.commercial and (not data.address or not data.ubigeo):
        fail("TAX_PROFILE_ADDRESS_REQUIRED", "Completa el domicilio fiscal y el ubigeo.", 422)
    if data.tax_regime != "NRUS":
        verify_tax_rate(data.default_affectation, data.default_tax_rate, data.reduced_rate_verified)
        for profile in data.tax_profiles.values():
            verify_tax_rate(profile.affectation, profile.tax_rate, data.reduced_rate_verified)
        if settings.commercial:
            verify_commercial_treatment(data.default_affectation, data.default_tax_rate,
                                       {key: profile.model_dump() for key, profile in data.tax_profiles.items()})
    ids = [int(key) for key in data.tax_profiles if key != "delivery"] if data.tax_regime != "NRUS" else []
    if ids:
        found = set(db.scalars(select(Product.id).where(Product.id.in_(ids), Product.business_id == user.business_id,
                                                       Product.branch_id == user.branch_id)))
        if found != set(ids):
            fail("TAX_PRODUCT_OUTSIDE_SCOPE", "Un perfil de producto no pertenece a esta sucursal", 422)
    issuer = issuer_for(db, user, lock=True)
    if data.expected_version != (issuer.version if issuer else 0):
        fail("VERSION_CONFLICT", "La configuración cambió; vuelve a consultarla")
    if issuer:
        has_documents = db.scalar(select(FiscalDocument.id).where(FiscalDocument.issuer_id == issuer.id).limit(1))
        if has_documents and (data.ruc != issuer.ruc or data.environment != issuer.environment):
            fail("ISSUER_IDENTITY_FROZEN", "Un emisor con comprobantes no puede cambiar de RUC ni ambiente")
        if settings.commercial:
            if data.ruc != issuer.ruc and (issuer.provider_token_ciphertext or issuer.development_token_ciphertext
                    or db.scalar(select(FiscalSeries.id).where(FiscalSeries.issuer_id == issuer.id).limit(1))):
                fail("ISSUER_IDENTITY_FROZEN", "El RUC del emisor ya tiene una vinculación fiscal.")
            if data.tax_regime == "NRUS" and issuer.tax_regime != "NRUS":
                pending = select(FiscalDocument.id).where(FiscalDocument.issuer_id == issuer.id,
                    FiscalDocument.document_type == "01", FiscalDocument.local_status.notin_(("accepted", "rejected", "exception")))
                if db.scalar(pending.limit(1)):
                    fail("FISCAL_PENDING_INVOICES", "Concilia las facturas pendientes antes de cambiar al Nuevo RUS.")
                for row in db.scalars(select(FiscalSeries).where(FiscalSeries.issuer_id == issuer.id,
                                      FiscalSeries.document_type == "01", FiscalSeries.enabled.is_(True)).with_for_update()):
                    row.enabled = False
        issuer.version += 1
    else:
        issuer = FiscalIssuer(business_id=user.business_id, branch_id=user.branch_id, version=1)
        db.add(issuer)
    values = data.model_dump(mode="json", exclude={"series", "expected_version", "verification_confirmed"})
    if data.expected_version:
        for omitted in {"verification_note", "address", "ubigeo", "establishment_code"} - data.model_fields_set:
            values.pop(omitted)
    values["default_tax_rate"] = data.default_tax_rate
    if data.tax_regime == "NRUS":
        # These columns describe itemised IGV regimes only. Keep existing profiles
        # dormant; a newly created NRUS issuer uses the existing column defaults.
        for key in ("default_affectation", "default_tax_rate", "reduced_rate_verified", "tax_profiles"):
            values.pop(key)
    for key, value in values.items():
        setattr(issuer, key, value)
    issuer.verified_at = utcnow()
    db.flush()
    if not settings.commercial:
        rows = list(db.scalars(select(FiscalSeries).where(FiscalSeries.issuer_id == issuer.id).with_for_update()))
        for row in rows:
            row.enabled = False
        for requested in data.series:
            matching = next((row for row in rows if row.environment == issuer.environment and row.ruc == issuer.ruc
                             and row.document_type == requested.document_type and row.series == requested.series), None)
            if matching:
                matching.enabled = requested.enabled
            else:
                db.add(FiscalSeries(issuer_id=issuer.id, environment=issuer.environment, ruc=issuer.ruc,
                                    document_type=requested.document_type, series=requested.series,
                                    last_number=0, enabled=requested.enabled))
    db.add(FiscalTaxProfile(issuer_id=issuer.id, revision=issuer.version,
                           snapshot=profile_data(issuer), verified_by=user.user_id))
    db.flush()
    return settings_output(db, user)


def scoped_order(db: Session, user: AuthContext, order_id: int, *, lock=False) -> Order:
    query = select(Order).where(Order.id == order_id, Order.business_id == user.business_id,
                                Order.branch_id == user.branch_id)
    order = db.scalar(query.with_for_update().execution_options(populate_existing=True) if lock else query)
    if not order:
        fail("ORDER_NOT_FOUND", "Pedido no disponible en esta sucursal", 404)
    return order


def visible_documents(user: AuthContext):
    query = select(FiscalDocument).where(FiscalDocument.business_id == user.business_id,
                                        FiscalDocument.branch_id == user.branch_id)
    settings = FiscalSettings.from_env()
    if settings.commercial:
        query = query.where(FiscalDocument.environment == "production")
    elif settings.production_scope:
        query = query.where(FiscalDocument.environment == "production", FiscalDocument.ruc == PILOT_RUC)
    return query


def scoped_document(db: Session, user: AuthContext, document_id: str, *, lock=False) -> FiscalDocument:
    query = visible_documents(user).where(FiscalDocument.id == document_id)
    document = db.scalar(query.with_for_update().execution_options(populate_existing=True) if lock else query)
    if not document:
        fail("FISCAL_DOCUMENT_NOT_FOUND", "Comprobante no disponible en esta sucursal", 404)
    return document


def ensure_sale_ready(db: Session, order: Order, expected_version: int):
    if order.version != expected_version:
        fail("ORDER_VERSION_CONFLICT", "El pedido cambió; vuelve a preparar el comprobante")
    if order.status in {"draft", "cancelled"}:
        fail("ORDER_NOT_ISSUABLE", "El pedido debe estar confirmado y no cancelado")
    if order.delivery_fee_status != "final":
        fail("DELIVERY_QUOTE_PENDING", "Confirma la tarifa final del envío antes de emitir")
    paid = db.scalar(select(func.coalesce(func.sum(Payment.amount), 0)).where(
        Payment.order_id == order.id, Payment.business_id == order.business_id, Payment.status == "confirmed"))
    refunded = db.scalar(select(func.coalesce(func.sum(CashMovement.amount), 0)).join(
        CashSession, CashSession.id == CashMovement.cash_session_id).where(
        CashMovement.order_id == order.id, CashMovement.movement_type == "refund",
        CashSession.business_id == order.business_id, CashSession.branch_id == order.branch_id))
    if order.payment_status != "paid" or money(paid) - money(refunded) < money(order.total) or money(order.total) <= ZERO:
        fail("SALE_NOT_FULLY_PAID", "La emisión requiere una venta totalmente cobrada")
    if db.scalar(select(PaymentEvidence.id).where(PaymentEvidence.order_id == order.id,
                PaymentEvidence.business_id == order.business_id,
                PaymentEvidence.status.in_(["evidence_received", "under_review"])).limit(1)):
        fail("PAYMENT_REVIEW_PENDING", "Revisa los comprobantes de pago pendientes antes de emitir")
    if db.scalar(select(OrderPaymentRequest.id).where(OrderPaymentRequest.order_id == order.id,
                OrderPaymentRequest.business_id == order.business_id, OrderPaymentRequest.branch_id == order.branch_id,
                OrderPaymentRequest.status.notin_(["paid", "superseded", "waived", "cancelled", "declined"])).limit(1)):
        fail("PAYMENT_REQUEST_PENDING", "Liquida las solicitudes pendientes antes de emitir")


def allocations(total: Decimal, weights: list[Decimal]) -> list[Decimal]:
    """Proportional cents, deterministic and exactly summing to total."""
    denominator = sum(weights, ZERO)
    if denominator <= ZERO:
        fail("SALE_TOTAL_INCONSISTENT", "No hay conceptos con importe positivo", 422)
    result, allocated = [], ZERO
    for index, weight in enumerate(weights):
        part = total - allocated if index == len(weights) - 1 else money(total * weight / denominator)
        # Rounding must never exceed the outstanding budget on small invoices.
        part = min(max(part, ZERO), total - allocated)
        result.append(part)
        allocated += part
    return result


def calculate_line(description: str, gross: Decimal, discount: Decimal, profile: dict | None, **fields) -> dict:
    affectation = profile["affectation"] if profile else None
    rate = Decimal(str(profile["tax_rate"])) if profile else None
    total = money(gross - discount)
    base = money(total / (1 + rate / 100)) if affectation == "10" else total
    tax = total - base
    return {"description": description, "gross_amount": amount(gross), "discount": amount(discount),
            "net_amount": amount(base), "tax_amount": amount(tax), "total": amount(total),
            "affectation": affectation, "tax_rate": amount(rate) if rate is not None else None, **fields}


def sale_tax_profile(issuer: FiscalIssuer, key: str) -> dict | None:
    if issuer.tax_regime == "NRUS":
        # A consolidated regime is not an exemption or an unaffected sale.
        return None
    profile = issuer.tax_profiles.get(key)
    if profile is None:
        if key == "delivery":
            fail("DELIVERY_TAX_PROFILE_REQUIRED", "Confirma la afectación tributaria del envío", 422)
        profile = {"affectation": issuer.default_affectation, "tax_rate": amount(issuer.default_tax_rate)}
    verify_tax_rate(profile["affectation"], profile["tax_rate"], issuer.reduced_rate_verified)
    return profile


def customer_for(data: PreviewInput, total: Decimal) -> dict:
    customer = data.customer.model_dump(mode="json")
    if data.document_type == "01" and (customer["document_type"] != "RUC" or not customer["document_number"] or not customer["name"]):
        fail("INVOICE_CUSTOMER_REQUIRED", "La factura requiere RUC y razón social del adquirente", 422)
    if data.document_type == "03" and (total > Decimal("700") or data.buyer_identification_requested):
        if not customer["document_number"] or not customer["name"]:
            fail("CUSTOMER_IDENTIFICATION_REQUIRED", "Completa el documento y el nombre del cliente para identificarlo en la boleta", 422)
    return customer


def sale_snapshot(db: Session, issuer: FiscalIssuer, order: Order, data: PreviewInput) -> dict:
    items = sorted((item for item in order.items if item.status not in {"cancelled", "superseded"}), key=lambda item: item.id)
    if not items:
        fail("EMPTY_SALE", "No hay productos para emitir", 422)
    gross = [money(item.line_total) for item in items]
    if any(value < ZERO for value in gross) or any(item.quantity <= ZERO for item in items):
        fail("SALE_TOTAL_INCONSISTENT", "Revisa las cantidades e importes de la venta", 422)
    discount = money(order.discount)
    if (sum(gross, ZERO) != money(order.subtotal) or discount < ZERO or discount > sum(gross, ZERO)
            or money(order.total) != sum(gross, ZERO) - discount + money(order.delivery_fee)):
        fail("SALE_TOTAL_INCONSISTENT", "Los conceptos y el total guardado del pedido no coinciden", 422)
    if discount > ZERO and discount == money(order.promotion_discount or ZERO):
        # The POS froze these discounts against specific products at checkout.
        shares = [money(item.promotion_discount or ZERO) for item in items]
        if sum(shares, ZERO) != discount or any(share < ZERO or share > value for share, value in zip(shares, gross)):
            fail("SALE_TOTAL_INCONSISTENT", "El descuento de la promoción no coincide con las líneas del pedido.", 422)
    else:
        shares = allocations(discount, gross)
    lines = []
    for item, value, share in zip(items, gross, shares):
        profile = sale_tax_profile(issuer, str(item.product_id))
        description = item.product_name + (f" · {item.variant_name}" if item.variant_name else "")
        lines.append(calculate_line(description, value, share, profile, order_item_id=item.id,
                                    product_id=item.product_id, quantity=str(item.quantity), unit_price=amount(item.unit_price)))
    if money(order.delivery_fee) > ZERO:
        profile = sale_tax_profile(issuer, "delivery")
        lines.append(calculate_line("Servicio de entrega", money(order.delivery_fee), ZERO, profile,
                                    order_item_id=None, product_id=None, quantity="1", unit_price=amount(order.delivery_fee)))
    return {"order_id": order.id, "order_folio": order.folio, "order_version": order.version,
            "document_type": data.document_type, "issuer": profile_data(issuer),
            "customer": customer_for(data, money(order.total)), "items": lines,
            "subtotal": amount(order.subtotal), "discount": amount(discount), "delivery_fee": amount(order.delivery_fee),
            "taxable_base": amount(sum((Decimal(line["net_amount"]) for line in lines if line["affectation"] == "10"), ZERO)),
            "tax_amount": amount(sum((Decimal(line["tax_amount"]) for line in lines), ZERO)),
            "total": amount(order.total), "currency": issuer.currency,
            "issued_at": utcnow().astimezone(ZoneInfo("America/Lima")).date().isoformat()}


def note_snapshot(db: Session, user: AuthContext, issuer: FiscalIssuer, order: Order, data: PreviewInput) -> dict:
    if issuer.environment == "development" and data.reason_code is None:
        fail("NOTE_REASON_CODE_REQUIRED", "Selecciona explícitamente el motivo tributario de la nota", 422)
    if data.reason_code is not None and data.reason_code not in VERIFIED_NOTE_REASON_CODES.get(data.document_type, set()):
        fail("NOTE_REASON_CODE_NOT_VERIFIED", "El motivo tributario de la nota no está habilitado en esta integración local", 422)
    original = scoped_document(db, user, data.original_document_id, lock=True)
    if original.order_id != order.id or original.document_type not in {"01", "03"} or original.local_status != "accepted":
        fail("NOTE_ORIGINAL_INVALID", "La nota debe vincular un comprobante original aceptado del mismo pedido")
    if original.environment != issuer.environment or original.ruc != issuer.ruc:
        fail("NOTE_ISSUER_MISMATCH", "La nota debe conservar el emisor y ambiente del comprobante original")
    original_nrus = original.snapshot["issuer"].get("tax_regime") == "NRUS"
    if original_nrus != (issuer.tax_regime == "NRUS"):
        fail("NOTE_REGIME_REVIEW_REQUIRED", "El régimen cambió desde la emisión. Revisa el tratamiento del comprobante original antes de preparar la nota.", 422)
    total = money(data.adjustment_amount)
    previous = list(db.scalars(select(FiscalDocument).where(FiscalDocument.original_document_id == original.id,
               FiscalDocument.document_type == "07", FiscalDocument.local_status.notin_(["rejected", "exception"]))))
    full_void = issuer.environment == "development" and data.document_type == "07" and data.reason_code == "01"
    if full_void and (total != Decimal(original.snapshot["total"]) or previous):
        fail("NOTE_VOID_REQUIRES_FULL_ORIGINAL", "La anulación exige el importe íntegro del comprobante original y ninguna nota de crédito previa vigente", 422)
    if data.document_type == "07" and total + sum((Decimal(row.snapshot["total"]) for row in previous), ZERO) > Decimal(original.snapshot["total"]):
        fail("CREDIT_EXCEEDS_ORIGINAL", "Las notas de crédito reservadas superan el importe original")
    supplied_customer = data.customer.model_dump(mode="json")
    if any(supplied_customer.values()) and supplied_customer != original.snapshot["customer"]:
        fail("NOTE_CUSTOMER_MISMATCH", "La nota debe conservar el adquirente del comprobante original", 422)
    groups = {(line["affectation"], line["tax_rate"]) for line in original.snapshot["items"] if Decimal(line["total"]) > 0}
    if len(groups) != 1:
        fail("NOTE_ALLOCATION_REQUIRED", "Esta prueba admite notas con una única afectación tributaria; un ajuste mixto requiere asignación por concepto", 422)
    affectation, rate = next(iter(groups))
    if original_nrus:
        if original.document_type != "03" or affectation is not None or rate is not None:
            fail("NOTE_REGIME_REVIEW_REQUIRED", "El comprobante original de Nuevo RUS requiere revisión antes de preparar una nota.", 422)
        profile = None
    else:
        verify_tax_rate(affectation, rate, issuer.reduced_rate_verified)
        profile = {"affectation": affectation, "tax_rate": rate}
    if full_void:
        # Cancelling a whole document must preserve its exact concepts, discounts
        # and tax rounding, rather than recomputing a single aggregate adjustment.
        financial_values = {key: deepcopy(original.snapshot[key]) for key in (
            "items", "subtotal", "discount", "delivery_fee", "total", "taxable_base", "tax_amount")}
    else:
        line = calculate_line(data.reason, total, ZERO, profile, order_item_id=None, product_id=None,
                              quantity="1", unit_price=amount(total))
        financial_values = {"items": [line], "subtotal": amount(total), "discount": "0.00", "delivery_fee": "0.00",
                            "total": amount(total), "taxable_base": line["net_amount"] if affectation == "10" else "0.00",
                            "tax_amount": line["tax_amount"]}
    result = deepcopy(original.snapshot)
    result.update(document_type=data.document_type, order_version=order.version,
                  issuer=profile_data(issuer), **financial_values, reason=data.reason,
                  original_document_id=original.id, original_file_name=original.file_name,
                  original_document_type=original.document_type,
                  issued_at=utcnow().astimezone(ZoneInfo("America/Lima")).date().isoformat())
    result["issuer"]["establishment_code"] = original.snapshot["issuer"].get("establishment_code", "0000")
    # Preserve snapshots and hashes of historical practice requests without this field.
    result.pop("reason_code", None)
    if data.reason_code is not None:
        result["reason_code"] = data.reason_code
    return result


def ensure_provider_contract(snapshot: dict, *, issue_time=None):
    """Validate the pure provider mapping without reserving identity or sending.

    Practice deliberately keeps its broader historical simulator behavior.
    The preview uses a synthetic identity/time on the snapshot's Lima date;
    confirmation also checks its actual frozen timestamp before reserving.
    """
    if snapshot.get("environment") not in {"development", "production"}:
        return
    from .body import create_provider_body
    try:
        validation_time = issue_time or datetime.fromisoformat(snapshot["issued_at"] + "T12:00:00-05:00")
        file_name = f"{snapshot['issuer']['ruc']}-{snapshot['document_type']}-{snapshot['series']}-00000001"
        create_provider_body(snapshot, file_name=file_name, issue_time=validation_time)
    except (KeyError, TypeError, ValueError):
        fail("PROVIDER_CONTRACT_UNSUPPORTED",
             "Los datos seleccionados aún no tienen un contrato APISUNAT verificado. Revisa la afectación, "
             "las tasas y los datos del cliente. No se reservó numeración ni se envió el comprobante.", 422)


def prepare_preview(db: Session, user: AuthContext, data: PreviewInput, *, lock=False) -> dict:
    order = scoped_order(db, user, data.order_id, lock=lock)
    if order.version != data.expected_version:
        fail("ORDER_VERSION_CONFLICT", "El pedido cambió; vuelve a preparar el comprobante")
    issuer = issuer_for(db, user, lock=lock)
    if not issuer or not issuer.verified_at:
        fail("ISSUER_NOT_CONFIGURED", "Configura y confirma los datos fiscales de esta sucursal", 422)
    if issuer.business_regime_changed:
        fail("FISCAL_LINK_REGIME", "El régimen del emisor cambió. Confirma la conexión del negocio para esta sucursal.", 409)
    settings = FiscalSettings.from_env()
    issues = []
    if issuer.environment == "production" or settings.hosted:
        if not settings.matches_issuer(issuer):
            fail("FISCAL_PILOT_SCOPE_MISMATCH", "El emisor no corresponde a esta sucursal.", 403)
        if not settings.production_issuance_enabled:
            issues.append({"code": "FISCAL_PILOT_PAUSED",
                           "message": "Puedes revisar los importes. La emisión está pausada."})
        else:
            try:
                issuer_credentials(issuer)
            except ValueError:
                fail("FISCAL_PRODUCTION_CREDENTIAL_REQUIRED", "Verifica la conexión de este emisor.", 409)
        if settings.production_scope and data.document_type == "03" and not data.customer.document_number:
            fail("FISCAL_PILOT_BUYER_REQUIRED", "Ingresa el documento del cliente para la boleta del piloto.", 422)
    elif issuer.environment not in {"mock", "development"}:
        fail("PRODUCTION_DISABLED", "La emisión de producción está deshabilitada", 403)
    if data.document_type not in allowed_types(issuer):
        fail("DOCUMENT_NOT_ALLOWED_FOR_REGIME", "El régimen configurado no permite este comprobante", 422)
    if data.document_type in {"01", "03"}:
        ensure_sale_ready(db, order, data.expected_version)
        if db.scalar(select(FiscalDocument.id).where(FiscalDocument.environment == issuer.environment,
                                                    FiscalDocument.primary_order_id == order.id).limit(1)):
            fail("SALE_ALREADY_FISCALIZED", "La venta ya tiene un comprobante reservado; consulta su estado")
        snapshot = sale_snapshot(db, issuer, order, data)
    else:
        snapshot = note_snapshot(db, user, issuer, order, data)
    prefix = (snapshot.get("original_document_type") or data.document_type) == "01"
    candidates = list(db.scalars(select(FiscalSeries).where(FiscalSeries.issuer_id == issuer.id,
                 FiscalSeries.environment == issuer.environment, FiscalSeries.ruc == issuer.ruc,
                 FiscalSeries.document_type == data.document_type, FiscalSeries.enabled.is_(True))
                 .order_by(FiscalSeries.id)))
    candidates = [row for row in candidates if row.series.startswith("F" if prefix else "B")]
    if len(candidates) != 1:
        fail("SERIES_CONFIGURATION_REQUIRED", "Debe existir una única serie habilitada para este tipo y comprobante original", 422)
    snapshot["series_id"] = candidates[0].id
    snapshot["series"] = candidates[0].series
    snapshot["environment"] = issuer.environment
    try:
        ensure_provider_contract(snapshot)
    except CodedHTTPException as error:
        if issuer.tax_regime != "NRUS" or error.code != "PROVIDER_CONTRACT_UNSUPPORTED":
            raise
        issues.append({"code": "NRUS_CONTRACT_UNVERIFIED",
                       "message": "Esta combinación de datos de la boleta aún no tiene un formato de Nuevo RUS verificado en APISUNAT Desarrollo. Puedes revisar el importe sin reservar numeración."})
    return {"preview_hash": digest(snapshot), "snapshot": snapshot, "issues": issues, "emission_allowed": not issues,
            "environment": issuer.environment, "allowed_document_types": allowed_types(issuer)}


def fingerprint(data: DocumentInput) -> str:
    values = data.model_dump(mode="json")
    # An absent additive field must preserve receipts created before its addition.
    if values.get("reason_code") is None:
        values.pop("reason_code", None)
    if not data.buyer_identification_requested:
        values.pop("buyer_identification_requested", None)
    return digest(values)


def existing_receipt(db: Session, user: AuthContext, key: str, expected_fingerprint: str) -> FiscalDocument | None:
    existing = db.scalar(visible_documents(user).where(FiscalDocument.idempotency_key == key))
    if existing and existing.request_fingerprint != expected_fingerprint:
        fail("IDEMPOTENCY_CONFLICT", "La clave ya identifica otra solicitud fiscal")
    return existing


def create_document(db: Session, user: AuthContext, data: DocumentInput, key: str) -> FiscalDocument:
    if not key or len(key) > 120 or any(ord(char) < 33 or ord(char) > 126 for char in key):
        fail("IDEMPOTENCY_KEY_REQUIRED", "Envía una clave de idempotencia válida", 422)
    request_hash = fingerprint(data)
    existing = existing_receipt(db, user, key, request_hash)
    if existing:
        return existing
    # Serialize all coverage checks for this sale, then recover a concurrent
    # identical request before validating the now-reserved order again.
    scoped_order(db, user, data.order_id, lock=True)
    existing = existing_receipt(db, user, key, request_hash)
    if existing:
        return existing
    preview = prepare_preview(db, user, data, lock=True)
    if not preview["emission_allowed"]:
        issue = preview["issues"][0]
        fail(issue["code"], issue["message"], 409 if issue["code"] == "FISCAL_PILOT_PAUSED" else 422)
    if preview["preview_hash"] != data.preview_hash:
        fail("PREVIEW_EXPIRED", "Los datos fiscales cambiaron; revisa una nueva vista previa")
    snapshot = preview["snapshot"]
    issue_time = utcnow()
    ensure_provider_contract(snapshot, issue_time=issue_time)
    series = db.scalar(select(FiscalSeries).where(FiscalSeries.id == snapshot["series_id"],
                         FiscalSeries.enabled.is_(True)).with_for_update())
    if not series or series.last_number >= 99999999:
        fail("SERIES_EXHAUSTED", "La serie no está disponible para una nueva emisión")
    number = series.last_number + 1
    series.last_number = number
    file_name = f"{snapshot['issuer']['ruc']}-{data.document_type}-{series.series}-{number:08d}"
    document = FiscalDocument(business_id=user.business_id, branch_id=user.branch_id, issuer_id=series.issuer_id,
        order_id=data.order_id, primary_order_id=data.order_id if data.document_type in {"01", "03"} else None,
        environment=preview["environment"], ruc=snapshot["issuer"]["ruc"], document_type=data.document_type,
        series=series.series, number=number, file_name=file_name, snapshot=snapshot, preview_hash=data.preview_hash,
        request_fingerprint=request_hash, idempotency_key=key, original_document_id=data.original_document_id,
        created_by=user.user_id, local_status="queued", issue_time=issue_time, faults=[], notes=[])
    db.add(document)
    db.flush()
    db.add_all([FiscalConcept(document_id=document.id, order_item_id=line.get("order_item_id"), snapshot=line)
                for line in snapshot["items"]])
    db.add(FiscalJob(document_id=document.id, kind="send", status="queued"))
    from .thermal_receipts import freeze_presentation
    presentation = freeze_presentation(db, user, data.order_id, data.document_type)
    event_data = {"file_name": file_name, "preview_hash": data.preview_hash, "environment": document.environment}
    if presentation:
        event_data["presentation"] = presentation
    db.add(FiscalEvent(document_id=document.id, event="issuance_reserved", actor_id=user.user_id,
                      payload=event_data))
    db.flush()
    return document


def serialize_document(db: Session, document: FiscalDocument) -> dict:
    from .thermal_receipts import reserved_thermal_width, ticket_pending
    artifacts = db.execute(select(FiscalArtifact.id, FiscalArtifact.kind, FiscalArtifact.format,
        FiscalArtifact.media_type).where(FiscalArtifact.document_id == document.id)).all()
    width = reserved_thermal_width(db, document)
    files = {(file.kind, file.format) for file in artifacts}
    accepted = document.local_status == "accepted" and document.provider_status == "ACEPTADO"
    thermal_available = bool(width and document.environment in {"development", "production"} and ("xml", "") in files
        and (accepted and files.intersection({("pdf", "ticket58mm"), ("pdf", "ticket80mm")})
             or ticket_pending(document) and ("pdf", "ticket80mm") in files))
    if document.local_status != "accepted":
        artifacts = [file for file in artifacts if file.kind != "pdf"]
    return {"id": document.id, "order_id": document.order_id, "document_type": document.document_type,
            "series": document.series, "number": document.number, "file_name": document.file_name,
            "environment": document.environment, "local_status": document.local_status,
            "provider_status": document.provider_status, "provider_document_id": document.provider_document_id,
            "version": document.version, "total": document.snapshot["total"], "currency": document.snapshot["currency"],
            "created_at": document.created_at.isoformat(), "faults": document.faults, "notes": document.notes,
            "artifacts": [{"id": artifact.id, "kind": artifact.kind, "format": artifact.format,
                "media_type": artifact.media_type,
                "download_url": f"/api/v1/fiscal/documents/{document.id}/artifacts/{artifact.id}"} for artifact in artifacts],
            "snapshot": document.snapshot, "print_wait_supported": document.environment in {"production", "development"},
            "pos_thermal_available": thermal_available,
            "pos_thermal_width_mm": width}


def enqueue_reconcile(db: Session, user: AuthContext, document: FiscalDocument) -> FiscalDocument:
    # Match the worker's lock order: job first, document second.
    job = db.scalar(select(FiscalJob).where(FiscalJob.document_id == document.id).with_for_update())
    document = scoped_document(db, user, document.id, lock=True)
    if document.local_status == "exception":
        return document
    if job and job.status == "running":
        return document
    kind = "artifacts" if document.local_status in {"accepted", "rejected"} else "reconcile"
    if kind == "artifacts":
        files = {(row.kind, row.format) for row in db.scalars(select(FiscalArtifact).where(FiscalArtifact.document_id == document.id))}
        required = {("xml", ""), ("cdr", "")}
        if document.local_status == "accepted":
            required.update(("pdf", value) for value in ("A4", "A5", "ticket58mm", "ticket80mm"))
        if required.issubset(files):
            return document
    if not job:
        job = FiscalJob(document_id=document.id)
        db.add(job)
    if job.kind == kind and job.status == "queued":
        return document
    job.kind, job.status, job.available_at = kind, "queued", utcnow()
    job.lease_hash, job.lease_until = None, None
    job.attempts = 0
    db.add(FiscalEvent(document_id=document.id, event="reconciliation_requested", actor_id=user.user_id,
                      payload={"previous_status": document.local_status}))
    db.flush()
    return document


def operation_receipt(db: Session, user: AuthContext, scope: str, key: str, request_fingerprint: str) -> dict | None:
    if not key or len(key) > 120 or any(ord(char) < 33 or ord(char) > 126 for char in key):
        fail("IDEMPOTENCY_KEY_REQUIRED", "Envía una clave de operación válida", 422)
    receipt = db.scalar(select(IdempotencyRecord).where(IdempotencyRecord.business_id == user.business_id,
                         IdempotencyRecord.scope == scope, IdempotencyRecord.idempotency_key == key))
    if receipt:
        if receipt.response_body.get("fingerprint") != request_fingerprint:
            fail("IDEMPOTENCY_CONFLICT", "La clave ya identifica otra operación fiscal")
        return receipt.response_body["result"]
    return None


def save_operation_receipt(db: Session, user: AuthContext, scope: str, key: str, request_fingerprint: str, result: dict):
    db.add(IdempotencyRecord(business_id=user.business_id, scope=scope, idempotency_key=key, response_code=202,
                             response_body={"fingerprint": request_fingerprint, "result": result}))
    db.flush()
