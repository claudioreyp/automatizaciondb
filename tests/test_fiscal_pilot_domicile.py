from dataclasses import replace
from unittest.mock import ANY, MagicMock

import pytest
from sqlalchemy import select

from app.database import SessionLocal
from app.fiscal.models import FiscalDocument, FiscalIssuer, FiscalJob, FiscalSeries, FiscalTaxProfile
from app.fiscal.service import profile_data
from app.auth import AuthContext
from app.fiscal.tax_treatment import TaxTreatmentInput, save_tax_treatment
from scripts import enroll_fiscal_pilot as pilot
from test_fiscal_enrollment import candidate


@pytest.fixture
def revision(candidate, monkeypatch):
    record, settings, provider = candidate
    with SessionLocal.begin() as db:
        pilot.enroll(db, record, settings, provider, apply=True)
        db.scalar(select(FiscalSeries).where(FiscalSeries.document_type == "01")).last_number = 9
    provider.check_connection = lambda *_: pytest.fail("A correction must not contact the provider")
    monkeypatch.setattr(pilot, "check_database", MagicMock())
    monkeypatch.setattr(pilot, "check_scope", MagicMock())
    record.address_correction_from_version = 1
    record.profile.address = "Domicilio corregido"
    record.profile.ubigeo = "200114"
    record.profile.verification_note = "Domicilio cotejado con la ficha actualizada"
    return record, settings, provider


def test_correction_is_audited_once_and_preserves_issuer_and_numbering(revision):
    record, settings, provider = revision
    with SessionLocal.begin() as db:
        issuer = db.scalar(select(FiscalIssuer))
        before = profile_data(issuer)
        persona = issuer.provider_persona_id
        assert pilot.enroll(db, record, settings, provider, apply=False) == "ADDRESS_CORRECTION_VERIFIED"
        assert profile_data(issuer) == before
        assert pilot.enroll(db, record, settings, provider, apply=True) == "ADDRESS_CORRECTED_ISSUANCE_PAUSED"
    with SessionLocal.begin() as db:
        assert pilot.enroll(db, record, settings, provider, apply=True) == "ALREADY_ENROLLED"
        issuer = db.scalar(select(FiscalIssuer))
        assert issuer.provider_persona_id == persona
        assert profile_data(issuer) == before | {"address": "Domicilio corregido", "ubigeo": "200114",
                                                 "verification_note": record.profile.verification_note, "version": 2}
        revisions = db.scalars(select(FiscalTaxProfile).order_by(FiscalTaxProfile.revision)).all()
        assert len(revisions) == 2 and revisions[1].snapshot == profile_data(issuer)
        assert revisions[0].snapshot["verification_note"] == before["verification_note"]
        assert revisions[1].verified_by == "operator:" + record.verified_by
        assert dict(db.execute(select(FiscalSeries.series, FiscalSeries.last_number)).all()) == {"F123": 9, "B123": 0}
        assert db.scalar(select(FiscalDocument.id)) is None and db.scalar(select(FiscalJob.id)) is None
    pilot.check_scope.assert_called_with(ANY, allow_empty=False)
    assert pilot.check_database.call_count == 3


@pytest.mark.parametrize("drift", ["default_affectation", "legal_name"])
def test_redeploy_retains_owner_reviewed_treatment_but_rejects_other_drift(revision, drift):
    record, settings, provider = revision
    with SessionLocal.begin() as db:
        assert pilot.enroll(db, record, settings, provider, apply=True) == "ADDRESS_CORRECTED_ISSUANCE_PAUSED"
        issuer = db.scalar(select(FiscalIssuer))
        owner = AuthContext("verified-owner", "owner", issuer.business_id, issuer.branch_id)
        data = TaxTreatmentInput(expected_version=issuer.version, products={"affectation": "10", "tax_rate": "18.00"},
            delivery={"affectation": "30", "tax_rate": "0.00"}, reduced_rate_verified=False,
            verification_confirmed=True, verification_note="Tratamiento cotejado por el titular")
        save_tax_treatment(db, owner, data)
    with SessionLocal.begin() as db:
        assert pilot.enroll(db, record, settings, provider, apply=True) == "ALREADY_ENROLLED"
        issuer = db.scalar(select(FiscalIssuer))
        assert issuer.tax_profiles["delivery"]["affectation"] == "30" and issuer.version == 3
        setattr(issuer, drift, "20" if drift == "default_affectation" else "Otra empresa")
        db.flush()
        with pytest.raises(ValueError, match="CONFIGURED_DIFFERENTLY"):
            pilot.enroll(db, record, settings, provider, apply=True)


@pytest.mark.parametrize("difference,expected", [("version", "ADDRESS_VERSION_CONFLICT"),
    ("business", "POS_SCOPE_MISMATCH"), ("legal_name", "CONFIGURED_DIFFERENTLY"),
    ("persona", "CONFIGURED_DIFFERENTLY"), ("series", "SERIES_MISMATCH"), ("enabled", "PAUSED_PILOT"),
    ("note_only", "CONFIGURED_DIFFERENTLY")])
def test_correction_rejects_conflicting_profile_and_active_issuance(revision, difference, expected):
    record, settings, provider = revision
    if difference == "version":
        record.address_correction_from_version = 2
    elif difference == "business":
        record.business_slug = "another-business"
    elif difference == "legal_name":
        record.profile.legal_name = "Different company"
    elif difference == "persona":
        record.persona_id = "another-provider-issuer"
    elif difference == "series":
        record.profile.series[0].series = "F987"
        record.reviewed_last_numbers["F987"] = record.reviewed_last_numbers.pop("F123")
    elif difference == "enabled":
        settings = replace(settings, production_issuance_enabled=True)
    elif difference == "note_only":
        record.profile.address, record.profile.ubigeo = "Dirección sintética", "150101"
    with SessionLocal.begin() as db, pytest.raises(ValueError, match=expected):
        pilot.enroll(db, record, settings, provider, apply=True)
    with SessionLocal.begin() as db:
        assert db.scalar(select(FiscalIssuer.version)) == 1


def test_address_marker_cannot_enroll_another_database_or_missing_issuer(candidate, monkeypatch):
    record, settings, provider = candidate
    record.address_correction_from_version = 1
    with SessionLocal.begin() as db, pytest.raises(RuntimeError, match="DATABASE_MISMATCH"):
        pilot.enroll(db, record, settings, provider, apply=True)
    monkeypatch.setattr(pilot, "check_database", MagicMock())
    monkeypatch.setattr(pilot, "check_scope", MagicMock())
    with SessionLocal.begin() as db, pytest.raises(ValueError, match="REQUIRES_EXISTING_ISSUER"):
        pilot.enroll(db, record, settings, provider, apply=True)
