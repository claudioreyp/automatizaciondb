"""Owner-managed credential for the production issuer enrolled on this POS branch."""
from datetime import timezone
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError
from sqlalchemy import exists, or_, select, text
from sqlalchemy.exc import IntegrityError

from ..device_auth import aware
from ..models import Branch, Membership, utcnow
from ..services import audit
from .models import FiscalIssuer, FiscalSeries
from .security import ProviderCredentials, commercial_link_cipher, issuer_credentials, pilot_link_cipher
from .schemas import BusinessFiscalConnection, EstablishmentCode, SettingsInput, StrictModel
from .service import fail, issuer_for, profile_data, save_settings
from .transport import ApiSunatClient, ProviderError


class LinkInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    environment: Literal["production", "development"]
    persona_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,100}$", repr=False)
    persona_token: SecretStr = Field(min_length=16, max_length=2048)
    confirmed_ruc: str = Field(pattern=r"^[0-9]{11}$")
    boleta_series: str = Field(pattern=r"^B[A-Z0-9]{3}$")
    factura_series: str | None = Field(default=None, pattern=r"^F[A-Z0-9]{3}$")
    identity_confirmed: bool = False


class LinkStatus(BaseModel):
    business_id: int
    branch_id: int
    environment: Literal["production", "development"] = "production"
    profile_ready: bool
    ruc: str | None
    legal_name: str | None
    tax_regime: str | None
    configured: bool
    boleta_series: str | None
    factura_series: str | None
    checked_at: str | None
    issuance_enabled: bool
    version: int = 0
    business_connections: list[BusinessFiscalConnection] = Field(default_factory=list)
    shared_issuer_id: int | None = None
    establishment_code: str | None = None


class SharedLinkInput(StrictModel):
    source_issuer_id: int = Field(gt=0)
    source_version: int = Field(ge=1)
    expected_version: int = Field(ge=0)
    confirmed_ruc: str = Field(pattern=r"^[0-9]{11}$")
    establishment_code: EstablishmentCode
    boleta_series: str = Field(pattern=r"^B[A-Z0-9]{3}$")
    factura_series: str | None = Field(default=None, pattern=r"^F[A-Z0-9]{3}$")
    identity_confirmed: bool


REQUEST_SCHEMA = {"requestBody": {"required": True, "content": {
    "application/json": {"schema": LinkInput.model_json_schema()}}}}


async def read_form(request):
    # FastAPI's standard JSON validation may include a submitted secret in error details.
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        fail("FISCAL_LINK_FORMAT", "Envía la vinculación desde el formulario.", 415)
    raw = bytearray()
    try:
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 16384:
                fail("FISCAL_LINK_SIZE", "La solicitud supera el tamaño permitido.", 413)
            raw.extend(chunk)
        try:
            return LinkInput.model_validate_json(raw)
        except ValidationError:
            fail("FISCAL_LINK_INPUT", "Revisa la credencial, el RUC y las series.", 422)
    finally:
        raw.clear()


def active_series(db, issuer, *, lock=False, environment="production"):
    query = select(FiscalSeries).where(FiscalSeries.issuer_id == issuer.id,
        FiscalSeries.environment == environment, FiscalSeries.ruc == issuer.ruc, FiscalSeries.enabled.is_(True),
        FiscalSeries.document_type.in_(("01", "03"))).order_by(FiscalSeries.id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return list(db.scalars(query))


def status(db, user, settings):
    issuer = issuer_for(db, user)
    ready = settings.matches_issuer(issuer) and bool(issuer.provider_persona_id)
    series = {row.document_type: row.series for row in active_series(db, issuer)} if ready else {}
    checked = aware(issuer.provider_link_checked_at) if ready else None
    configured = False
    if ready:
        try:
            issuer_credentials(issuer)
            configured = True
        except ValueError:
            pass
    return {"business_id": user.business_id, "branch_id": user.branch_id, "environment": "production",
            "profile_ready": ready, "ruc": issuer.ruc if ready else None,
            "legal_name": issuer.legal_name if ready else None, "tax_regime": issuer.tax_regime if ready else None,
            "configured": configured, "boleta_series": series.get("03"), "factura_series": series.get("01"),
            "checked_at": checked.astimezone(timezone.utc).isoformat() if checked else None,
            "issuance_enabled": configured and settings.production_issuance_enabled}


def confirmed_series(db, issuer, settings, form, *, lock=False):
    if not settings.matches_issuer(issuer) or not issuer.provider_persona_id:
        fail("FISCAL_LINK_PROFILE", "Se necesita el alta verificada del emisor en el piloto.", 409)
    if form.confirmed_ruc != issuer.ruc or form.persona_id != issuer.provider_persona_id:
        fail("FISCAL_LINK_IDENTITY", "El RUC y el personaId deben corresponder a la ficha verificada del emisor.", 422)
    rows = active_series(db, issuer, lock=lock)
    if len(rows) != 2 or {row.document_type: row.series for row in rows} != {
            "01": form.factura_series, "03": form.boleta_series}:
        fail("FISCAL_LINK_SERIES", "Utiliza las dos series exclusivas que figuran en la ficha del piloto.", 409)
    return rows


def verify_and_save(db, user, settings, form):
    issuer = issuer_for(db, user)
    rows = confirmed_series(db, issuer, settings, form)
    initial_state = (issuer.version, issuer.provider_token_ciphertext)
    token = form.persona_token.get_secret_value()
    try:
        if not token.isascii() or not token.isprintable():
            raise ValueError
        credentials = ProviderCredentials(form.persona_id, token, "production")
    except ValueError:
        fail("FISCAL_LINK_INPUT", "Revisa el personaToken de producción.", 422)
    try:
        ciphertext = pilot_link_cipher(issuer).encrypt(token.encode("ascii"))
    except ValueError:
        fail("FISCAL_LINK_KEY_UNAVAILABLE", "El almacenamiento seguro de esta sucursal no está disponible.", 503)
    provider = ApiSunatClient(credentials, settings=settings)
    previous = {}
    try:
        for row in rows:
            reply = provider.check_connection(row.document_type, row.series)
            # lastDocument authenticates the enrolled personaId, type, series and environment.
            # The enrollment ties personaId to RUC even for an empty series.
            if reply.get("ruc") is not None and str(reply["ruc"]) != issuer.ruc:
                fail("FISCAL_LINK_IDENTITY", "APISUNAT devolvió otro RUC para esta credencial.", 422)
            last = int(reply["lastNumber"] or 0)
            if last >= 99999999 or int(reply["suggestedNumber"]) != last + 1:
                fail("FISCAL_LINK_NUMBERING", "Revisa la numeración de la serie en APISUNAT.", 409)
            previous[row.document_type] = last
    except ProviderError:
        fail("FISCAL_LINK_UNVERIFIED", "APISUNAT no pudo verificar la credencial y ambas series.", 502)
    issuer = issuer_for(db, user, lock=True)
    rows = confirmed_series(db, issuer, settings, form, lock=True)
    if initial_state != (issuer.version, issuer.provider_token_ciphertext):
        fail("FISCAL_LINK_CONFLICT", "La vinculación cambió durante la consulta. Vuelve a verificar.", 409)
    if any(previous[row.document_type] > row.last_number for row in rows):
        fail("FISCAL_LINK_NUMBERING", "APISUNAT tiene un correlativo posterior al del POS. Concilia la serie.", 409)
    issuer.provider_token_ciphertext = ciphertext
    issuer.provider_link_checked_at = utcnow()
    audit(db, user, "fiscal.provider_link.verified", "fiscal_issuer", issuer.id, issuer.business_id,
          {"environment": "production"}, branch_id=issuer.branch_id)
    db.commit()
    return status(db, user, settings)


def get_status(db, user, settings, environment):
    if not settings.commercial:
        if environment != "production":
            fail("FISCAL_LINK_ENVIRONMENT", "El piloto utiliza el ambiente de Producción.", 422)
        return status(db, user, settings)
    issuer = issuer_for(db, user)
    ready = settings.matches_issuer(issuer)
    configured = False
    checked = None
    series = {}
    if ready:
        checked = issuer.provider_link_checked_at if environment == "production" else issuer.development_checked_at
        series = {row.document_type: row.series for row in active_series(db, issuer, environment=environment)}
        try:
            issuer_credentials(issuer, environment)
            configured = bool(series.get("03"))
        except ValueError:
            pass
    return {"business_id": user.business_id, "branch_id": user.branch_id, "environment": environment,
            "profile_ready": ready, "ruc": issuer.ruc if ready else None,
            "legal_name": issuer.legal_name if ready else None, "tax_regime": issuer.tax_regime if ready else None,
            "configured": configured, "boleta_series": series.get("03"), "factura_series": series.get("01"),
            "checked_at": aware(checked).isoformat() if checked else None,
            "business_connections": business_connections(db, user, issuer) if environment == "production" else [],
            "shared_issuer_id": issuer.shared_issuer_id if ready and environment == "production" else None,
            "establishment_code": issuer.establishment_code if ready else None,
            "version": issuer.version if issuer else 0,
            "issuance_enabled": configured and environment == "production" and settings.production_issuance_enabled
                                and not issuer.business_regime_changed}


def _check_persona(db, issuer, form):
    # Two owners may verify the same provider persona simultaneously. Lock the
    # identity independently of either branch before checking its existing use.
    if db.get_bind().dialect.name == "postgresql":
        digest = sha256(f"pos-fiscal:{form.environment}:{form.persona_id}".encode()).digest()
        db.execute(text("SELECT pg_advisory_xact_lock(:id)"),
                   {"id": int.from_bytes(digest[:8], byteorder="big", signed=True)})
    field = FiscalIssuer.provider_persona_id if form.environment == "production" else FiscalIssuer.development_persona_id
    existing = getattr(issuer, field.key)
    if existing and existing != form.persona_id:
        fail("FISCAL_LINK_IDENTITY", "La empresa de APISUNAT debe coincidir con el vínculo anterior.", 409)
    conflict = db.scalar(select(FiscalIssuer.id).where(field == form.persona_id,
        or_(FiscalIssuer.business_id != issuer.business_id, FiscalIssuer.ruc != issuer.ruc)).limit(1))
    if conflict is not None:
        fail("FISCAL_LINK_IDENTITY", "La credencial no corresponde al emisor de esta sucursal.", 409)


def _assign_series(db, issuer, environment, requested):
    rows = list(db.scalars(select(FiscalSeries).where(
        FiscalSeries.issuer_id == issuer.id, FiscalSeries.ruc == issuer.ruc,
        FiscalSeries.environment == environment).with_for_update().execution_options(populate_existing=True)))
    existing = {(row.document_type, row.series): row for row in rows}
    for row in rows:
        row.enabled = (row.document_type, row.series) in requested
    for (kind, name), last in requested.items():
        row = existing.get((kind, name))
        if row is None:
            db.add(FiscalSeries(issuer_id=issuer.id, ruc=issuer.ruc, environment=environment,
                                document_type=kind, series=name, last_number=last, enabled=True))
        elif last > row.last_number:
            fail("FISCAL_LINK_NUMBERING", "APISUNAT registra un número posterior al reservado en el POS. Concilia esta serie.", 409)


def _connection_query(user, issuer):
    # A source branch must be accessible to this owner, even within the same business.
    query = select(FiscalIssuer, Branch.name).join(Branch, Branch.id == FiscalIssuer.branch_id).where(
        FiscalIssuer.business_id == user.business_id, Branch.business_id == user.business_id,
        Branch.id != user.branch_id, Branch.active.is_(True), Branch.archived_at.is_(None),
        FiscalIssuer.environment == "production", FiscalIssuer.shared_issuer_id.is_(None),
        FiscalIssuer.provider_token_ciphertext.is_not(None), FiscalIssuer.provider_link_checked_at.is_not(None),
        FiscalIssuer.verified_at.is_not(None))
    if user.staff_member_id is None:
        access = exists().where(Membership.auth_user_id == user.user_id, Membership.business_id == user.business_id,
                                Membership.active.is_(True), Membership.role == "owner",
                                or_(Membership.branch_id.is_(None), Membership.branch_id == Branch.id))
        query = query.where(access)
    if user.staff_member_id is not None or user.branch_ids is not None:
        query = query.where(Branch.id.in_(user.branch_ids or ()))
    if issuer:
        query = query.where(FiscalIssuer.ruc == issuer.ruc)
        if issuer.shared_issuer_id is not None:
            query = query.where(FiscalIssuer.id == issuer.shared_issuer_id)
    return query


def business_connections(db, user, issuer):
    if (not user.verified_account_session or "owner" not in {user.role, *user.roles}
            or issuer and issuer.provider_token_ciphertext is not None):
        return []
    return [BusinessFiscalConnection(issuer_id=row.id, branch_name=name, legal_name=row.legal_name,
                ruc=row.ruc, tax_regime=row.tax_regime, version=row.version)
            for row, name in db.execute(_connection_query(user, issuer).order_by(Branch.name, Branch.id))]


def _provider_series(credentials, settings, ruc, selected):
    provider = ApiSunatClient(credentials, settings=settings)
    requested = {}
    try:
        for kind, name in selected.items():
            result = provider.check_connection(kind, name)
            if result.get("ruc") is not None and str(result["ruc"]) != ruc:
                fail("FISCAL_LINK_IDENTITY", "El RUC devuelto por APISUNAT difiere de la ficha.", 422)
            previous = int(result["lastNumber"] or 0)
            if previous >= 99999999 or int(result["suggestedNumber"]) != previous + 1:
                fail("FISCAL_LINK_NUMBERING", "Revisa el correlativo de esta serie en APISUNAT.", 409)
            requested[kind, name] = previous
    except ProviderError:
        fail("FISCAL_LINK_UNVERIFIED", "APISUNAT no pudo verificar la credencial y las series indicadas.", 502)
    return requested


def save_shared_link(db, user, settings, form):
    if not settings.commercial or not user.verified_account_session or "owner" not in {user.role, *user.roles}:
        fail("FISCAL_OWNER_REQUIRED", "Ingresa con la cuenta del dueño para vincular las sucursales.", 403)
    issuer = issuer_for(db, user)
    if (issuer and issuer.provider_token_ciphertext is not None) or not form.identity_confirmed:
        fail("FISCAL_LINK_IDENTITY", "Revisa la identidad del emisor y el establecimiento.", 409)
    query = _connection_query(user, issuer).where(FiscalIssuer.id == form.source_issuer_id,
        FiscalIssuer.ruc == form.confirmed_ruc, FiscalIssuer.version == form.source_version)
    source = db.scalar(query)
    if not source or (issuer.version if issuer else 0) != form.expected_version:
        fail("FISCAL_LINK_CONFLICT", "Revisa la conexión disponible y la ficha de esta sucursal.", 409)
    if form.factura_series and source.tax_regime == "NRUS":
        fail("FISCAL_LINK_REGIME", "El Nuevo RUS solo permite vincular una serie de boleta.", 422)
    try:
        credentials = issuer_credentials(source)
    except ValueError:
        fail("FISCAL_LINK_UNVERIFIED", "La conexión del negocio requiere verificación.", 409)
    source_checked = source.provider_link_checked_at
    target_checked = issuer.provider_link_checked_at if issuer else None
    db.rollback()
    selected = {"03": form.boleta_series}
    if form.factura_series:
        selected["01"] = form.factura_series
    numbers = _provider_series(credentials, settings, form.confirmed_ruc, selected)
    source = db.scalar(query.with_for_update(of=FiscalIssuer).execution_options(populate_existing=True))
    issuer = issuer_for(db, user, lock=True)
    if (not source or source.provider_link_checked_at != source_checked
            or (issuer.version if issuer else 0) != form.expected_version
            or (issuer.provider_link_checked_at if issuer else None) != target_checked):
        fail("FISCAL_LINK_CONFLICT", "La configuración cambió. Vuelve a verificar las series.", 409)
    use_business_profile = issuer is None or issuer.tax_regime != source.tax_regime
    profile = profile_data(source if use_business_profile else issuer)
    profile.pop("version")
    if use_business_profile:
        # Product identifiers are local. A verified commercial rate applies to products by default.
        profile["tax_profiles"] = {k: v for k, v in source.tax_profiles.items() if k == "delivery"}
    profile["legal_name"] = source.legal_name
    profile["establishment_code"] = form.establishment_code
    try:
        save_settings(db, user, SettingsInput(**profile, series=[], expected_version=form.expected_version,
                                             verification_confirmed=True))
        issuer = issuer_for(db, user)
        _assign_series(db, issuer, "production", numbers)
        issuer.shared_issuer_id = source.id
        issuer.provider_persona_id = credentials.persona_id
        issuer.provider_link_checked_at = utcnow()
        audit(db, user, "fiscal.provider_link.shared", "fiscal_issuer", issuer.id, issuer.business_id,
              {"source_issuer_id": source.id, "series": selected}, branch_id=issuer.branch_id)
        db.commit()
    except IntegrityError:
        db.rollback()
        fail("FISCAL_LINK_SERIES_CONFLICT", "La ficha o la serie ya fue asignada. Revisa la sucursal.", 409)
    return get_status(db, user, settings, "production")


def save_link(db, user, settings, form):
    if not settings.commercial:
        if form.environment != "production" or not form.factura_series:
            fail("FISCAL_LINK_ENVIRONMENT", "Revisa el ambiente y ambas series del piloto.", 422)
        return verify_and_save(db, user, settings, form)

    issuer = issuer_for(db, user)
    if not settings.matches_issuer(issuer):
        fail("FISCAL_LINK_PROFILE", "Guarda primero la ficha fiscal de la sucursal.", 409)
    if form.environment == "production" and issuer.shared_issuer_id is not None:
        fail("FISCAL_LINK_SHARED", "Edita las series desde la conexión compartida del negocio.", 409)
    if not form.identity_confirmed or form.confirmed_ruc != issuer.ruc:
        fail("FISCAL_LINK_IDENTITY", "Coteja el RUC y el personaId en la ficha de APISUNAT.", 422)
    if form.factura_series and issuer.tax_regime == "NRUS":
        fail("FISCAL_LINK_REGIME", "El Nuevo RUS solo permite vincular una serie de boleta.", 422)
    token = form.persona_token.get_secret_value()
    try:
        if not token.isascii() or not token.isprintable():
            raise ValueError
        credentials = ProviderCredentials(form.persona_id, token, form.environment)
    except ValueError:
        fail("FISCAL_LINK_INPUT", "Revisa el personaToken y su ambiente de APISUNAT.", 422)
    try:
        encrypted = commercial_link_cipher(issuer, form.environment, form.persona_id).encrypt(token.encode("ascii"))
    except ValueError:
        fail("FISCAL_LINK_KEY_UNAVAILABLE", "El almacenamiento seguro de credenciales no está disponible.", 503)
    version = issuer.version
    previous_checked = issuer.provider_link_checked_at if form.environment == "production" else issuer.development_checked_at
    ruc = issuer.ruc
    # Do not occupy a database connection while the external service validates the token.
    db.rollback()
    selected = {"03": form.boleta_series}
    if form.factura_series:
        selected["01"] = form.factura_series
    requested = _provider_series(credentials, settings, ruc, selected)

    issuer = issuer_for(db, user, lock=True)
    if not issuer or issuer.version != version or issuer.ruc != ruc:
        fail("FISCAL_LINK_CONFLICT", "La ficha cambió durante la verificación. Vuelve a abrirla.", 409)
    production = form.environment == "production"
    if previous_checked != (issuer.provider_link_checked_at if production else issuer.development_checked_at):
        fail("FISCAL_LINK_CONFLICT", "Otra persona modificó este vínculo. Vuelve a verificar.", 409)
    try:
        _check_persona(db, issuer, form)
        _assign_series(db, issuer, form.environment, requested)
        now = utcnow()
        if production:
            issuer.provider_persona_id = form.persona_id
            issuer.provider_token_ciphertext = encrypted
            issuer.provider_link_checked_at = now
        else:
            issuer.development_persona_id = form.persona_id
            issuer.development_token_ciphertext = encrypted
            issuer.development_checked_at = now
        audit(db, user, "fiscal.provider_link.verified", "fiscal_issuer", issuer.id, issuer.business_id,
              {"environment": form.environment, "confirmed_ruc": ruc, "portal_identity_confirmed": True,
               "series": selected}, branch_id=issuer.branch_id)
        db.commit()
    except IntegrityError:
        db.rollback()
        fail("FISCAL_LINK_SERIES_CONFLICT", "Una serie ya pertenece a otra sucursal del emisor.", 409)
    return get_status(db, user, settings, form.environment)
