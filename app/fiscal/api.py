"""Fiscal operations for authorized POS staff in an enabled branch."""
import asyncio
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..auth import AuthContext, get_current_user, require_active_scope
from ..database import get_db
from ..models import BranchSettings
from ..pos_printing import local_printer_config
from ..printing_settings import thermal_device_options
from . import service
from .artifacts import read_artifact, spool_email
from .config import FiscalSettings
from .runner import wake_pilot_worker
from .print_updates import observe_print_updates
from .models import FiscalArtifact, FiscalDocument, FiscalEvent, FiscalSeries
from .schemas import (DocumentInput, DocumentOutput, DocumentsOutput, FiscalError, LocalMailOutput,
                      MailInput, PreviewInput, PreviewOutput, SettingsInput, SettingsOutput)
from .security import CredentialVault, issuer_credentials
from .transport import ApiSunatClient, ProviderError
from .identity import IdentityInput, IdentityOutput, limit_lookups, lookup_buyer_ruc, lookup_dni
from .padron import lookup_ruc
from . import owner_link
from .sales_access import (SalesGrantInput, can_manage_fiscal, can_sell, list_grants,
                           require_sale_access, set_grant)
from .thermal_receipts import ThermalPreviewInput, thermal_pdf_response, thermal_preview_response
from .tax_treatment import TaxTreatmentInput, save_tax_treatment

router = APIRouter(prefix="/api/v1/fiscal", tags=["Facturación electrónica del POS"], responses={
    status: {"model": FiscalError, "description": description} for status, description in (
        (403, "Personal, ámbito o ambiente no autorizado"), (404, "Recurso no disponible en la sucursal"),
        (409, "Estado, versión o idempotencia en conflicto"), (503, "Servicio fiscal temporalmente no disponible"))})


def fiscal_human(request: Request, user: AuthContext = Depends(get_current_user),
                db: Session = Depends(get_db)) -> AuthContext:
    settings = FiscalSettings.from_env()
    if not settings.enabled:
        service.fail("FISCAL_LOCAL_DISABLED", "El módulo fiscal local está deshabilitado", 404)
    if settings.hosted:
        if not settings.allows_scope(user.business_id, user.branch_id):
            service.fail("FISCAL_PILOT_UNAVAILABLE", "Facturación no disponible en esta sucursal.", 404)
    elif not request.client or request.client.host not in {"127.0.0.1", "::1"}:
        service.fail("FISCAL_LOOPBACK_ONLY", "La prueba fiscal está limitada a este equipo", 403)
    paired = bool(user.staff_member_id and user.device_id)
    if (request.headers.get("X-Integration-Token") or request.headers.get("X-Dev-Auth")
            or not (paired or settings.hosted and user.verified_account_session)):
        service.fail("FISCAL_HUMAN_PERMISSION_REQUIRED", "Ingresa con una cuenta autorizada del POS.", 403)
    if not user.business_id or not user.branch_id:
        service.fail("FISCAL_SCOPE_REQUIRED", "Selecciona negocio y sucursal", 403)
    require_active_scope(db, user.business_id, user.branch_id)
    return user


def fiscal_user(request: Request, user: AuthContext = Depends(get_current_user), db: Session = Depends(get_db)):
    fiscal_human(request, user, db)
    if not can_manage_fiscal(user):
        service.fail("FISCAL_HUMAN_PERMISSION_REQUIRED", "Se requiere un encargado autorizado mediante dispositivo y PIN", 403)
    return user


def fiscal_settings_reader(user: AuthContext = Depends(fiscal_human)):
    if not (can_manage_fiscal(user) or FiscalSettings.from_env().allows_scope(user.business_id, user.branch_id)
            and "owner" in {user.role, *user.roles}):
        service.fail("FISCAL_HUMAN_PERMISSION_REQUIRED", "Se requiere acceso a la configuración fiscal.", 403)
    return user


def fiscal_owner(user: AuthContext = Depends(fiscal_human)):
    if not FiscalSettings.from_env().allows_scope(user.business_id, user.branch_id):
        service.fail("FISCAL_PILOT_UNAVAILABLE", "Vinculación no disponible en esta sucursal.", 404)
    if "owner" not in {user.role, *user.roles}:
        service.fail("FISCAL_OWNER_REQUIRED", "Solo el dueño puede vincular este restaurante.", 403)
    return user


@router.get("/link", response_model=owner_link.LinkStatus)
def get_owner_link(response: Response, environment: Literal["development", "production"] = "production",
                   owner: AuthContext = Depends(fiscal_owner), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    return owner_link.get_status(db, owner, FiscalSettings.from_env(), environment)


@router.put("/link", response_model=owner_link.LinkStatus, openapi_extra=owner_link.REQUEST_SCHEMA)
async def save_owner_link(request: Request, response: Response, owner: AuthContext = Depends(fiscal_owner),
                          db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    form = await owner_link.read_form(request)
    return await run_in_threadpool(owner_link.save_link, db, owner, FiscalSettings.from_env(), form)


@router.put("/link/shared", response_model=owner_link.LinkStatus)
def save_business_connection(body: owner_link.SharedLinkInput, response: Response,
                             owner: AuthContext = Depends(fiscal_owner), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    return owner_link.save_shared_link(db, owner, FiscalSettings.from_env(), body)


@router.get("/development-sample")
def development_sample(response: Response, document_type: Literal["03", "01"] = "03",
                       owner: AuthContext = Depends(fiscal_owner), db: Session = Depends(get_db)):
    from .development_sample import build_sample
    settings = FiscalSettings.from_env()
    if not settings.commercial:
        service.fail("FISCAL_DEVELOPMENT_UNAVAILABLE", "La muestra no está disponible en esta instalación.", 404)
    response.headers["Cache-Control"] = "no-store"
    return build_sample(db, owner, settings, document_type)


def fiscal_sales_user(user: AuthContext = Depends(fiscal_human), db: Session = Depends(get_db)):
    pilot = FiscalSettings.from_env().allows_scope(user.business_id, user.branch_id)
    if not can_sell(db, user, pilot=pilot):
        service.fail("FISCAL_SALES_PERMISSION_REQUIRED", "No tienes permiso para emitir en esta sucursal", 403)
    return user


def sales_document(db, user, document_id):
    row = service.scoped_document(db, user, document_id)
    require_sale_access(db, user, row.order_id, row.document_type)
    return row


@router.post("/identity-lookup", response_model=IdentityOutput)
def identity_lookup(body: IdentityInput, response: Response,
                    user: AuthContext = Depends(fiscal_sales_user), db: Session = Depends(get_db)):
    """Read-only suggestion for a complete document in an authorized settings or sale context."""
    response.headers["Cache-Control"] = "no-store"
    if body.usage == "issuer":
        settings = FiscalSettings.from_env()
        pilot_owner = settings.allows_scope(user.business_id, user.branch_id) and "owner" in {user.role, *user.roles}
        if not can_manage_fiscal(user) and not pilot_owner:
            service.fail("FISCAL_HUMAN_PERMISSION_REQUIRED", "Se requiere acceso a la configuración fiscal", 403)
        if pilot_owner and settings.commercial:
            limit_lookups(user)
            return lookup_buyer_ruc(db, user, body.document_number)
        if pilot_owner:
            issuer = service.issuer_for(db, user)
            if not settings.matches_issuer(issuer) or body.document_number != issuer.ruc:
                service.fail("FISCAL_LINK_IDENTITY", "Consulta el RUC registrado para este emisor.", 422)
            limit_lookups(user)
            return lookup_buyer_ruc(db, user, body.document_number)
    else:
        require_sale_access(db, user, body.order_id)
        service.scoped_order(db, user, body.order_id)
    limit_lookups(user)
    if body.document_type == "RUC":
        if body.usage == "buyer":
            return lookup_buyer_ruc(db, user, body.document_number)
        return lookup_ruc(body.document_number)
    return lookup_dni(db, user, body.document_number)


@router.get("/sales-grants")
def grants(user: AuthContext = Depends(fiscal_user), db: Session = Depends(get_db)):
    return list_grants(db, user)


@router.put("/sales-grants/{member_id}")
def grant(member_id: int, body: SalesGrantInput, user: AuthContext = Depends(fiscal_user), db: Session = Depends(get_db)):
    return set_grant(db, user, member_id, body)


@router.get("/sales-profile")
def sales_profile(user: AuthContext = Depends(fiscal_sales_user), db: Session = Depends(get_db)):
    issuer = service.issuer_for(db, user)
    settings = FiscalSettings.from_env()
    if settings.hosted and not settings.matches_issuer(issuer):
        issuer = None
    if issuer and settings.commercial:
        try:
            issuer_credentials(issuer)
        except ValueError:
            issuer = None
    return {"configured": bool(issuer), "production_enabled": pilot_ready(settings, issuer),
            "production_preview_enabled": settings.matches_issuer(issuer), "issuer": {
        "environment": issuer.environment, "ruc": issuer.ruc, "tax_regime": issuer.tax_regime, "verified_at": issuer.verified_at,
        "series": [{"document_type": row.document_type, "series": row.series, "enabled": True}
                   for row in db.scalars(active_sales_series(issuer))],
    } if issuer else None}


@router.post("/thermal/preview")
def thermal_sample(body: ThermalPreviewInput, user: AuthContext = Depends(fiscal_human), db: Session = Depends(get_db)):
    from ..settings_service import require_settings_permission
    require_settings_permission(db, user, user.business_id, "printing")
    return thermal_preview_response(db, user, body)


@router.get("/documents/{document_id}/thermal/{width}")
def thermal(document_id: str, width: int, user: AuthContext = Depends(fiscal_sales_user), db: Session = Depends(get_db)):
    return thermal_pdf_response(db, sales_document(db, user, document_id), width)


@router.get("/documents/{document_id}/receipt-printer")
def receipt_printer(document_id: str, response: Response, user: AuthContext = Depends(fiscal_sales_user),
                    db: Session = Depends(get_db)):
    row = sales_document(db, user, document_id)
    settings = db.scalar(select(BranchSettings).where(
        BranchSettings.business_id == row.business_id, BranchSettings.branch_id == row.branch_id))
    config = settings.printer_config if settings and isinstance(settings.printer_config, dict) else {}
    direct = local_printer_config(settings)
    response.headers["Cache-Control"] = "private, no-store"
    return {"branch_id": row.branch_id, "printer_name": direct["printer_name"].strip() if direct else None,
            **thermal_device_options(config)}


def pilot_ready(settings, issuer):
    if not settings.matches_issuer(issuer) or not settings.production_issuance_enabled or issuer.business_regime_changed:
        return False
    try:
        issuer_credentials(issuer)
    except ValueError:
        return False
    return True


def active_sales_series(issuer):
    return select(FiscalSeries).where(
        FiscalSeries.issuer_id == issuer.id, FiscalSeries.environment == issuer.environment,
        FiscalSeries.ruc == issuer.ruc, FiscalSeries.enabled.is_(True),
        FiscalSeries.document_type.in_(("03",) if issuer.tax_regime == "NRUS" else ("01", "03"))).order_by(FiscalSeries.id)


@router.post("/verify-connection")
def verify_connection(user: AuthContext = Depends(fiscal_settings_reader), db: Session = Depends(get_db)):
    settings = FiscalSettings.from_env()
    issuer = service.issuer_for(db, user)
    if not settings.matches_issuer(issuer):
        service.fail("FISCAL_PILOT_SCOPE_MISMATCH", "Completa el alta del emisor de producción.", 409)
    series = db.scalars(active_sales_series(issuer)).all()
    if not series:
        service.fail("SERIES_CONFIGURATION_REQUIRED", "Verifica la serie de esta sucursal.", 409)
    try:
        client = ApiSunatClient(issuer_credentials(issuer), settings=settings)
        for row in series:
            client.check_connection(row.document_type, row.series)
    except (ValueError, ProviderError):
        service.fail("FISCAL_CONNECTION_UNVERIFIED", "No se pudo verificar la credencial de esta empresa.", 503)
    return {"verified": True, "environment": "production", "checked_at": datetime.now(timezone.utc).isoformat()}


def settings_envelope(db, user):
    result = service.settings_output(db, user)
    configuration = FiscalSettings.from_env()
    if configuration.hosted:
        issuer = service.issuer_for(db, user)
        configured = False
        if configuration.commercial:
            result["business_connections"] = owner_link.business_connections(db, user, issuer)
        if configuration.matches_issuer(issuer):
            result["business_regime_changed"] = issuer.business_regime_changed
            try:
                issuer_credentials(issuer)
                configured = True
            except ValueError:
                pass
            date = db.scalar(select(func.min(func.coalesce(FiscalDocument.response_time, FiscalDocument.updated_at))).where(
                FiscalDocument.issuer_id == issuer.id, FiscalDocument.business_id == user.business_id,
                FiscalDocument.branch_id == user.branch_id, FiscalDocument.environment == "production",
                FiscalDocument.ruc == issuer.ruc, FiscalDocument.provider_status == "ACEPTADO"))
            result["first_production_accepted_at"] = date.isoformat() if date else None
        else:
            result.update(configured=False, issuer=None)
        result["production_enabled"] = pilot_ready(configuration, issuer)
        result["production_preview_enabled"] = configuration.matches_issuer(issuer)
        result["credential_status"] = {"configured": configured, "environment": "production"}
        return result
    result["credential_status"] = CredentialVault(configuration.root, configuration.key_file).metadata(
        user.business_id, user.branch_id)
    return result


@router.get("/settings", response_model=SettingsOutput)
def get_settings(user: AuthContext = Depends(fiscal_settings_reader), db: Session = Depends(get_db)):
    """Issuer, explicit tax configuration and server credential status; never secrets."""
    return settings_envelope(db, user)


@router.put("/settings", response_model=SettingsOutput)
def put_settings(body: SettingsInput, user: AuthContext = Depends(fiscal_settings_reader), db: Session = Depends(get_db)):
    settings = FiscalSettings.from_env()
    if settings.commercial and "owner" not in {user.role, *user.roles}:
        service.fail("FISCAL_OWNER_REQUIRED", "Solo el dueño puede configurar el emisor de esta sucursal.", 403)
    if settings.production_scope:
        service.fail("FISCAL_PILOT_ADMIN_ENROLLMENT", "El alta del piloto se gestiona desde el servidor.", 403)
    try:
        service.save_settings(db, user, body)
        db.commit()
    except IntegrityError:
        db.rollback()
        service.fail("FISCAL_CONFIGURATION_CONFLICT", "Otra operación reservó esta configuración o serie; vuelve a consultarla")
    return settings_envelope(db, user)


@router.post("/previews", response_model=PreviewOutput, response_model_exclude_none=True)
def preview(body: PreviewInput, user: AuthContext = Depends(fiscal_sales_user), db: Session = Depends(get_db)):
    """Read-only preview: exact Decimal amounts, no reservations or commercial effects."""
    require_sale_access(db, user, body.order_id, body.document_type)
    return service.prepare_preview(db, user, body)


@router.post("/documents", status_code=202, response_model=DocumentOutput, response_model_exclude_none=True)
def create(body: DocumentInput, idempotency_key: str = Header(alias="Idempotency-Key"),
           user: AuthContext = Depends(fiscal_sales_user), db: Session = Depends(get_db)):
    """Reserve one immutable document and durable job in a single transaction."""
    require_sale_access(db, user, body.order_id, body.document_type)
    try:
        document = service.create_document(db, user, body, idempotency_key)
        db.commit()
    except IntegrityError:
        db.rollback()
        document = service.existing_receipt(db, user, idempotency_key, service.fingerprint(body))
        if document is None:
            service.fail("FISCAL_RESERVATION_CONFLICT", "La venta o numeración ya está reservada; consulta los comprobantes")
    else:
        if document.environment in {"production", "development"} and document.local_status == "queued":
            wake_pilot_worker()
    return service.serialize_document(db, document)


@router.get("/documents", response_model=DocumentsOutput, response_model_exclude_none=True)
def documents(order_id: int | None = Query(default=None, gt=0), limit: int = Query(default=50, ge=1, le=100),
              offset: int = Query(default=0, ge=0), user: AuthContext = Depends(fiscal_sales_user), db: Session = Depends(get_db)):
    query = service.visible_documents(user)
    if not can_manage_fiscal(user):
        require_sale_access(db, user, order_id)
        query = query.where(FiscalDocument.document_type.in_(("01", "03")))
    if order_id:
        service.scoped_order(db, user, order_id)
        query = query.where(FiscalDocument.order_id == order_id)
    rows = list(db.scalars(query.order_by(FiscalDocument.created_at.desc(), FiscalDocument.id).offset(offset).limit(limit)))
    return {"items": [service.serialize_document(db, row) for row in rows], "limit": limit, "offset": offset}


@router.get("/documents/{document_id}", response_model=DocumentOutput, response_model_exclude_none=True)
def document(document_id: str, user: AuthContext = Depends(fiscal_sales_user), db: Session = Depends(get_db)):
    return service.serialize_document(db, sales_document(db, user, document_id))


_PRINT_WAIT_SECONDS = 2.0


@router.get("/documents/{document_id}/wait-for-print", response_model=DocumentOutput, response_model_exclude_none=True)
async def wait_for_print(document_id: str, response: Response, user: AuthContext = Depends(fiscal_sales_user),
                         db: Session = Depends(get_db)):
    """Read the same scoped document when a printable file arrives, or after a short timeout."""
    response.headers["Cache-Control"] = "no-store"

    def read():
        try:
            return document(document_id, user, db)
        finally:
            # Authentication and serialization share this session. Return its connection
            # to the pool before waiting, and start a fresh read after every signal.
            db.close()

    loop = asyncio.get_running_loop()
    deadline = loop.time() + _PRINT_WAIT_SECONDS
    # Subscribe before the first read so an archive commit cannot slip between them.
    with observe_print_updates(document_id) as changed:
        while True:
            changed.clear()
            result = await run_in_threadpool(read)
            state = result["local_status"]
            if not result["print_wait_supported"] or state not in {"queued", "sending", "pending", "accepted"}:
                return result
            if result["pos_thermal_available"]:
                return result
            if state == "accepted":
                has_pdf = any(file["kind"] == "pdf" and file["media_type"] == "application/pdf"
                              for file in result["artifacts"])
                if has_pdf:
                    return result
            remaining = deadline - loop.time()
            if remaining <= 0:
                return result
            try:
                await asyncio.wait_for(changed.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                # Covers a commit in another instance or during a rolling deployment.
                return await run_in_threadpool(read)


@router.post("/documents/{document_id}/reconcile", status_code=202, response_model=DocumentOutput, response_model_exclude_none=True)
def reconcile(document_id: str, idempotency_key: str = Header(alias="Idempotency-Key"),
              user: AuthContext = Depends(fiscal_sales_user), db: Session = Depends(get_db)):
    """Enqueue a bounded read reconciliation; never blindly resend an unknown bill."""
    row = sales_document(db, user, document_id)
    scope, fingerprint = f"fiscal:{user.branch_id}:reconcile:{document_id}", service.digest({"document_id": document_id})
    receipt = service.operation_receipt(db, user, scope, idempotency_key, fingerprint)
    if receipt:
        return receipt
    row = service.enqueue_reconcile(db, user, row)
    # The job/document lock serializes two identical recovery requests.
    receipt = service.operation_receipt(db, user, scope, idempotency_key, fingerprint)
    if receipt:
        return receipt
    result = service.serialize_document(db, row)
    service.save_operation_receipt(db, user, scope, idempotency_key, fingerprint, result)
    db.commit()
    if row.environment in {"production", "development"}:
        wake_pilot_worker()
    return result


@router.patch("/tax-treatment", response_model=SettingsOutput)
def update_tax_treatment(body: TaxTreatmentInput, user: AuthContext = Depends(fiscal_owner),
                         db: Session = Depends(get_db)):
    save_tax_treatment(db, user, body)
    db.commit()
    return settings_envelope(db, user)


@router.get("/documents/{document_id}/artifacts/{artifact_id}")
def artifact(document_id: str, artifact_id: str, user: AuthContext = Depends(fiscal_sales_user), db: Session = Depends(get_db)):
    row = sales_document(db, user, document_id)
    record = db.scalar(select(FiscalArtifact).where(FiscalArtifact.id == artifact_id, FiscalArtifact.document_id == row.id))
    if not record or (record.kind == "pdf" and row.local_status != "accepted"):
        service.fail("FISCAL_ARTIFACT_NOT_FOUND", "Archivo todavía no disponible", 404)
    configuration = FiscalSettings.from_env()
    try:
        content = read_artifact(record, configuration)
    except (OSError, ValueError):
        service.fail("FISCAL_ARTIFACT_UNAVAILABLE", "El archivo no está disponible o no supera la comprobación de integridad", 503)
    extension = "pdf" if record.kind == "pdf" else "zip" if record.media_type == "application/zip" else "xml"
    return Response(content, media_type=record.media_type,
        headers={"Content-Disposition": f'attachment; filename="{row.file_name}-{record.kind}.{extension}"',
                 "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.post("/documents/{document_id}/email", status_code=202, response_model=LocalMailOutput)
def email(document_id: str, body: MailInput, idempotency_key: str = Header(alias="Idempotency-Key"),
          user: AuthContext = Depends(fiscal_user), db: Session = Depends(get_db)):
    """Offline local mailbox only. This endpoint never connects to SMTP."""
    if FiscalSettings.from_env().hosted:
        service.fail("FISCAL_LOCAL_MAIL_ONLY", "El buzón de práctica está deshabilitado en producción.", 404)
    row = service.scoped_document(db, user, document_id, lock=True)
    scope = f"fiscal:{user.branch_id}:email:{document_id}"
    fingerprint = service.digest({"document_id": document_id, "email": body.email})
    receipt = service.operation_receipt(db, user, scope, idempotency_key, fingerprint)
    if receipt:
        return receipt
    if row.local_status != "accepted":
        service.fail("FISCAL_DOCUMENT_NOT_ACCEPTED", "Espera la aceptación del comprobante")
    record = db.scalar(select(FiscalArtifact).where(FiscalArtifact.document_id == row.id,
                                                    FiscalArtifact.kind == "pdf", FiscalArtifact.format == "A4"))
    if not record:
        service.fail("FISCAL_ARTIFACT_NOT_FOUND", "El PDF todavía no está disponible", 409)
    if not idempotency_key or len(idempotency_key) > 120:
        service.fail("IDEMPOTENCY_KEY_REQUIRED", "Envía una clave de operación válida", 422)
    configuration = FiscalSettings.from_env()
    try:
        content = read_artifact(record, configuration)
        result = spool_email(configuration.root, business_id=user.business_id, branch_id=user.branch_id,
                             document_id=row.id, email=body.email, idempotency_key=idempotency_key, pdf=content)
    except (OSError, ValueError):
        service.fail("FISCAL_LOCAL_MAIL_UNAVAILABLE", "No se pudo preparar el mensaje local", 503)
    db.add(FiscalEvent(document_id=row.id, event="local_mail_spooled", actor_id=user.user_id,
                      payload={"message_reference": result["message_reference"], "delivery_confirmed": False}))
    service.save_operation_receipt(db, user, scope, idempotency_key, fingerprint, result)
    db.commit()
    return result
