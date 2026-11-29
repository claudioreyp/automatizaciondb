"""Verify or enroll the single production pilot from a reviewed issuer profile.

Run as python -m scripts.enroll_fiscal_pilot PROFILE.json [--apply].
Secrets come from the server environment. No document is created or sent.
"""
import argparse
from pathlib import Path
from typing import Literal

from pydantic import Field
from sqlalchemy import select

from app.auth import AuthContext
from app.database import SessionLocal
from app.fiscal.config import FiscalSettings, PILOT_REGIME, PILOT_RUC
from app.fiscal.models import FiscalSeries
from app.fiscal.schemas import SettingsInput, StrictModel
from app.fiscal.security import production_credentials
from app.fiscal.service import issuer_for, save_settings
from app.fiscal.transport import ApiSunatClient
from app.models import Branch, Business


class Enrollment(StrictModel):
    business_id: int = Field(gt=0)
    branch_id: int = Field(gt=0)
    business_slug: str = Field(min_length=1, max_length=120)
    branch_slug: str = Field(min_length=1, max_length=120)
    persona_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,100}$")
    verified_by: str = Field(min_length=1, max_length=100)
    # Operator confirmations refer to the issuer's production portal and records.
    portal_regime: Literal["RMT"]
    exclusive_series_confirmed: Literal[True]
    reviewed_last_numbers: dict[str, int] = Field(min_length=2, max_length=2)
    replacement_token_installed: Literal[True]
    profile: SettingsInput


def verify_profile(enrollment, settings):
    profile = enrollment.profile
    if not settings.allows_scope(enrollment.business_id, enrollment.branch_id) or settings.production_issuance_enabled:
        raise ValueError("ENROLLMENT_REQUIRES_MATCHING_PAUSED_PILOT")
    if (profile.environment != "production" or profile.ruc != PILOT_RUC
            or profile.tax_regime != PILOT_REGIME or not profile.verification_confirmed
            or profile.expected_version != 0 or profile.currency != "PEN"):
        raise ValueError("ENROLLMENT_ISSUER_MISMATCH")
    if len(profile.series) != 2 or {row.document_type for row in profile.series if row.enabled} != {"01", "03"}:
        raise ValueError("ENROLLMENT_REQUIRES_BOTH_EXCLUSIVE_SERIES")
    if (set(enrollment.reviewed_last_numbers) != {row.series for row in profile.series}
            or any(not 0 <= n < 99999999 for n in enrollment.reviewed_last_numbers.values())):
        raise ValueError("ENROLLMENT_REQUIRES_REVIEWED_NUMBERING")


def numbering_floor(provider, item):
    answer = provider.check_connection(item.document_type, item.series)
    previous = int(answer["lastNumber"] or 0)
    if previous >= 99999999 or int(answer["suggestedNumber"]) != previous + 1:
        raise ValueError("ENROLLMENT_NUMBERING_CONFLICT")
    return previous


def enroll(db, enrollment, settings, provider, *, apply):
    verify_profile(enrollment, settings)
    business_query = select(Business).where(Business.id == enrollment.business_id,
        Business.slug == enrollment.business_slug, Business.status == "active")
    branch_query = select(Branch).where(Branch.id == enrollment.branch_id,
        Branch.business_id == enrollment.business_id, Branch.slug == enrollment.branch_slug,
        Branch.active.is_(True))
    business = db.scalar(business_query)
    branch = db.scalar(branch_query)
    if not business or not branch or business.currency != "PEN" or business.country_code != "PE":
        raise ValueError("ENROLLMENT_POS_SCOPE_MISMATCH")
    floors = {(item.document_type, item.series): numbering_floor(provider, item)
              for item in enrollment.profile.series}
    if any(enrollment.reviewed_last_numbers[series] != floor for (_, series), floor in floors.items()):
        raise ValueError("ENROLLMENT_PROVIDER_DIFFERS_FROM_ISSUER_RECORDS")
    # Finish remote reads before locking the target. Check identity again under lock.
    if apply and (not db.scalar(business_query.with_for_update())
                  or not db.scalar(branch_query.with_for_update())):
        raise ValueError("ENROLLMENT_POS_SCOPE_MISMATCH")
    user = AuthContext("operator:" + enrollment.verified_by, "owner", business.id, branch.id)
    issuer = issuer_for(db, user, lock=apply)
    if issuer:
        if not settings.matches_issuer(issuer) or issuer.provider_persona_id != enrollment.persona_id:
            raise ValueError("ENROLLMENT_ALREADY_CONFIGURED_DIFFERENTLY")
        rows = db.scalars(select(FiscalSeries).where(FiscalSeries.issuer_id == issuer.id,
            FiscalSeries.environment == "production", FiscalSeries.enabled.is_(True)))
        existing = {(row.document_type, row.series): row.last_number for row in rows}
        if existing != floors:
            raise ValueError("ENROLLMENT_SERIES_MISMATCH")
        return "ALREADY_ENROLLED"
    if not apply:
        return "SCOPE_AND_NUMBERING_VERIFIED"
    save_settings(db, user, enrollment.profile)
    issuer = issuer_for(db, user, lock=True)
    issuer.provider_persona_id = enrollment.persona_id
    for row in db.scalars(select(FiscalSeries).where(FiscalSeries.issuer_id == issuer.id)):
        row.last_number = floors[(row.document_type, row.series)]
    db.flush()
    return "ENROLLED_ISSUANCE_PAUSED"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        enrollment = Enrollment.model_validate_json(args.profile.read_bytes())
        settings = FiscalSettings.from_env()
        verify_profile(enrollment, settings)
        credentials = production_credentials(enrollment.persona_id)
        provider = ApiSunatClient(credentials, settings=settings)
        with SessionLocal() as db:
            result = enroll(db, enrollment, settings, provider, apply=args.apply)
            if args.apply:
                db.commit()
            else:
                db.rollback()
        print(result)
    except Exception as exc:
        # The public failure code is useful; SQL and Pydantic error text can contain data.
        code = getattr(exc, "code", None) or (exc.args[0] if type(exc) is ValueError and exc.args else None)
        safe_code = code if isinstance(code, str) and code.replace("_", "").isalnum() and code.isupper() and len(code) < 80 else type(exc).__name__
        parser.exit(1, f"ENROLLMENT_FAILED [{safe_code}]\n")


if __name__ == "__main__":
    main()
