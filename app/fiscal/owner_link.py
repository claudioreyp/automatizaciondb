"""Owner-managed credential for the production issuer enrolled on this POS branch."""
from datetime import timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError
from sqlalchemy import select

from ..device_auth import aware
from ..models import utcnow
from ..services import audit
from .models import FiscalSeries
from .security import ProviderCredentials, issuer_credentials, pilot_link_cipher
from .service import fail, issuer_for
from .transport import ApiSunatClient, ProviderError


class LinkInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    environment: Literal["production"]
    persona_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,100}$", repr=False)
    persona_token: SecretStr = Field(min_length=16, max_length=2048)
    confirmed_ruc: str = Field(pattern=r"^[0-9]{11}$")
    boleta_series: str = Field(pattern=r"^B[A-Z0-9]{3}$")
    factura_series: str = Field(pattern=r"^F[A-Z0-9]{3}$")


class LinkStatus(BaseModel):
    business_id: int
    branch_id: int
    environment: Literal["production"] = "production"
    profile_ready: bool
    ruc: str | None
    legal_name: str | None
    tax_regime: str | None
    configured: bool
    boleta_series: str | None
    factura_series: str | None
    checked_at: str | None
    issuance_enabled: bool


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


def active_series(db, issuer, *, lock=False):
    query = select(FiscalSeries).where(FiscalSeries.issuer_id == issuer.id,
        FiscalSeries.environment == "production", FiscalSeries.ruc == issuer.ruc, FiscalSeries.enabled.is_(True),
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
