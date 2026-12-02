"""POS thermal copies, read-only synthetic preview and issuance-time presentation."""
import logging
from typing import Literal

from fastapi import Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import BranchSettings, Business, Membership, Payment, StaffMember
from ..receipt_branding import MAX_LOGO_URL, normalized_logo, receipt_presentation
from .artifacts import read_artifact
from .config import FiscalSettings
from .models import FiscalArtifact, FiscalEvent, FiscalIssuer
from .thermal_pdf import render_receipt
from .thermal_source import signed_receipt


class ThermalPreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_type: Literal["01", "03"]
    width: Literal[58, 80]
    logo_data_url: str | None = Field(default=None, max_length=MAX_LOGO_URL)
    footer: str = Field(default="", max_length=500)
    subtitle: str = Field(default="", max_length=80)

    @field_validator("logo_data_url")
    @classmethod
    def valid_logo(cls, value):
        return normalized_logo(value) if value else None


def freeze_presentation(db, user, order_id, document_type):
    if document_type not in {"01", "03"}:
        return None
    seller = None
    if user.staff_member_id:
        staff = db.scalar(select(StaffMember).where(
            StaffMember.id == user.staff_member_id, StaffMember.business_id == user.business_id))
        if staff:
            seller = " ".join(word.strip() for word in (staff.first_name, staff.last_name) if word and word.strip()) or "Caja"
    elif user.verified_account_session:
        scope = ((Membership.business_id == user.business_id)
                 & (Membership.branch_id.is_(None) | (Membership.branch_id == user.branch_id)))
        if user.is_superadmin:
            scope = Membership.role == "superadmin"
        seller = db.scalar(select(Membership.full_name).where(Membership.auth_user_id == user.user_id,
            Membership.active.is_(True), scope).order_by(Membership.branch_id.desc().nulls_last(), Membership.id).limit(1))
        if seller is not None:
            seller = seller.strip() or "Caja"
    if not seller:
        return None
    settings = db.scalar(select(BranchSettings.printer_config).where(
        BranchSettings.business_id == user.business_id, BranchSettings.branch_id == user.branch_id)) or {}
    width = 58 if settings.get("paper_width_mm") == 58 else 80
    payments = db.scalars(select(Payment.method).where(Payment.business_id == user.business_id,
        Payment.order_id == order_id, Payment.status == "confirmed").distinct().order_by(Payment.method))
    methods = {"cash": "Efectivo", "card": "Tarjeta", "yape": "Yape", "plin": "Plin",
               "transfer": "Transferencia", "bank_transfer": "Transferencia", "other": "Otro"}
    return {**receipt_presentation(db, user.business_id, user.branch_id, document_type),
            "version": 1, "seller": seller, "staff_member_id": user.staff_member_id, "width": width,
            "payment_methods": [methods.get(method, method) for method in payments]}


def reserved_presentation(db, row):
    if row.document_type not in {"01", "03"}:
        return None
    # Select the presentation of this reservation only; legacy events have no such key.
    payload = db.scalar(select(FiscalEvent.payload).where(
        FiscalEvent.document_id == row.id, FiscalEvent.event == "issuance_reserved").limit(1))
    presentation = (payload or {}).get("presentation") or {}
    return presentation if presentation.get("version") == 1 and presentation.get("seller") else None


def reserved_thermal_width(db, row):
    if row.document_type not in {"01", "03"}:
        return None
    # Status polling and archival only need the configured width, not the frozen logo.
    presentation = FiscalEvent.payload["presentation"]
    snapshot = db.execute(select(presentation["width"], presentation["version"],
        presentation["seller"].as_string() != "").where(
        FiscalEvent.document_id == row.id, FiscalEvent.event == "issuance_reserved").limit(1)).first()
    if snapshot:
        width, version, has_seller = snapshot
        if version == 1 and has_seller and width in (58, 80):
            return width
    return None


def pdf_response(content, name):
    return Response(content=content, media_type="application/pdf", headers={
        "Content-Disposition": f'inline; filename="{name}"', "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff"})


def ticket_pending(row):
    return (row.local_status == "pending" and row.provider_status == "PENDIENTE"
            and bool(row.provider_document_id))


def thermal_pdf_response(db: Session, row, width: int):
    from .service import fail
    if width not in (58, 80):
        fail("THERMAL_WIDTH_INVALID", "Elige papel de 58 u 80 mm.", 422)
    presentation = reserved_presentation(db, row)
    early = ticket_pending(row)
    if (not presentation or not (early or row.local_status == "accepted" and row.provider_status == "ACEPTADO")
            or row.environment not in {"development", "production"}):
        fail("THERMAL_RECEIPT_UNAVAILABLE", "Este documento conserva su PDF original de APISUNAT.", 409)
    files = {(file.kind, file.format): file for file in db.scalars(
        select(FiscalArtifact).where(FiscalArtifact.document_id == row.id))}
    xml = files.get(("xml", ""))
    pdf = files.get(("pdf", "ticket80mm")) if early else (files.get(("pdf", f"ticket{width}mm"))
        or files.get(("pdf", "ticket80mm")) or files.get(("pdf", "ticket58mm")))
    if not xml or not pdf:
        fail("THERMAL_EVIDENCE_PENDING", "Faltan los archivos aceptados para verificar esta copia.", 409)
    settings = FiscalSettings.from_env()
    try:
        data = signed_receipt(row, read_artifact(xml, settings), read_artifact(pdf, settings),
                              require_signature_value=early)
        content = render_receipt(data, presentation, width, environment=row.environment)
    except Exception as error:
        # Third-party PDF, XML and image readers have different decoding exceptions.
        # Keep the original provider PDF available if the evidence does not reconcile.
        logging.getLogger(__name__).warning("Fiscal thermal copy unavailable for %s (%s)", row.id, type(error).__name__)
        fail("THERMAL_EVIDENCE_UNVERIFIED", "No se pudo verificar esta copia. Abre el PDF original de APISUNAT.", 409)
    prefix = "DESARROLLO-" if row.environment == "development" else ""
    return pdf_response(content, f"{row.file_name}-{prefix}POS-{width}mm.pdf")


def sample_receipt(document_type, issuer_name="Restaurante de muestra", ruc="00000000000",
                   address="Av. Principal 123", nrus=False):
    """Illustrative data. The QR deliberately carries no taxpayer/document identity."""
    factura = document_type == "01"
    return {"id": ("F" if factura else "B")+"001-00000001", "type": document_type, "issuer_name": issuer_name,
            "ruc": ruc, "address": address, "datetime": "28/11/2026   14:57:00",
            "customer_name": "Comercial de muestra S.A.C." if factura else "Cliente de muestra",
            "customer_doc": "RUC 20000000000" if factura else "DNI 00000001",
            "items": [{"qty": "1", "description": "Pizza artesanal", "price": "24", "total": "24"},
                      {"qty": "2", "description": "Limonada", "price": "3", "total": "6"}],
            "tax_summary": [("Op. gravada", "25.42"), ("IGV (18%)", "4.58")], "total": "30",
            "terms": "Contado", "legend": "TREINTA CON 00/100 SOLES", "nrus": bool(nrus and not factura),
            "qr": "MUESTRA DEL POS - SIN VALOR TRIBUTARIO"}


def thermal_preview_response(db: Session, user, body: ThermalPreviewInput):
    issuer = db.scalar(select(FiscalIssuer).where(FiscalIssuer.business_id == user.business_id,
                                                 FiscalIssuer.branch_id == user.branch_id))
    # An illustrative factura may still be viewed in settings for NRUS. Never label
    # a synthetic factura with that issuer, whose POS cannot issue this document.
    if issuer and not (issuer.tax_regime == "NRUS" and body.document_type == "01"):
        data = sample_receipt(body.document_type, issuer.legal_name, issuer.ruc, issuer.address,
                              nrus=issuer.tax_regime == "NRUS")
    elif issuer:
        data = sample_receipt(body.document_type)
    else:
        business = db.scalar(select(Business.name).where(Business.id == user.business_id))
        data = sample_receipt(body.document_type, business or "Restaurante de muestra")
    presentation = {**body.model_dump(), "seller": "Jorge Pérez", "payment_methods": ["Efectivo"]}
    return pdf_response(render_receipt(data, presentation, body.width, environment="sample"), "muestra-termica-pos.pdf")
