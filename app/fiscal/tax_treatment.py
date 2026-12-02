from typing import Literal

from pydantic import Field
from sqlalchemy.orm import Session

from ..auth import AuthContext
from . import service
from .config import FiscalSettings
from .models import FiscalTaxProfile
from .schemas import StrictModel, TaxProfile


TREATMENT_FIELDS = {"default_affectation", "default_tax_rate", "tax_profiles", "reduced_rate_verified", "verification_note"}
OWNER_CHANGE = "owner_tax_treatment"


class TaxTreatmentInput(StrictModel):
    expected_version: int = Field(ge=1)
    products: TaxProfile
    delivery: TaxProfile | None
    reduced_rate_verified: bool
    verification_note: str = Field(min_length=5, max_length=2000)
    verification_confirmed: Literal[True]


def save_tax_treatment(db: Session, user: AuthContext, data: TaxTreatmentInput) -> None:
    issuer = service.issuer_for(db, user, lock=True)
    settings = FiscalSettings.from_env()
    if not settings.matches_issuer(issuer):
        service.fail("FISCAL_PILOT_SCOPE_MISMATCH", "El emisor no corresponde a esta sucursal.", 403)
    if settings.commercial and issuer.tax_regime == "NRUS":
        service.fail("FISCAL_NRUS_TREATMENT", "La boleta del Nuevo RUS usa el tratamiento de su régimen.", 422)
    if issuer.version != data.expected_version:
        service.fail("VERSION_CONFLICT", "La configuración fiscal cambió. Vuelve a cargarla antes de guardar.")
    profiles = dict(issuer.tax_profiles or {})
    if data.delivery is None:
        profiles.pop("delivery", None)
    else:
        profiles["delivery"] = data.delivery.model_dump(mode="json")
    service.verify_tax_rate(data.products.affectation, data.products.tax_rate, data.reduced_rate_verified)
    for profile in profiles.values():
        service.verify_tax_rate(profile["affectation"], profile["tax_rate"], data.reduced_rate_verified)
    if settings.commercial:
        service.verify_commercial_treatment(data.products.affectation, data.products.tax_rate, profiles)
    issuer.default_affectation = data.products.affectation
    issuer.default_tax_rate = data.products.tax_rate
    issuer.tax_profiles = profiles
    issuer.reduced_rate_verified = data.reduced_rate_verified
    issuer.verification_note = data.verification_note
    issuer.verified_at = service.utcnow()
    issuer.version += 1
    db.add(FiscalTaxProfile(issuer_id=issuer.id, revision=issuer.version,
                            snapshot={**service.profile_data(issuer), "change": OWNER_CHANGE},
                            verified_by=user.user_id))
    db.flush()
