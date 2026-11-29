from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.database import SessionLocal
from app.fiscal.config import FiscalSettings, PILOT_RUC
from app.fiscal.models import FiscalIssuer, FiscalSeries, FiscalTaxProfile
from scripts.enroll_fiscal_pilot import Enrollment, enroll


@pytest.fixture
def candidate(tenant, monkeypatch):
    scope = tenant["business_id"], tenant["branch_id"]
    settings = FiscalSettings(enabled=True, production_scope=scope)
    monkeypatch.setattr(FiscalSettings, "from_env", lambda: settings)
    record = Enrollment(business_id=scope[0], branch_id=scope[1], business_slug="test-restaurant",
        branch_slug="main", persona_id="issuer-example", verified_by="operator-fixture", portal_regime="RMT",
        exclusive_series_confirmed=True, reviewed_last_numbers={"F123":4, "B123":0},
        replacement_token_installed=True, profile={
            "expected_version":0, "environment":"production", "ruc":PILOT_RUC,
            "legal_name":"Emisor sintético", "address":"Dirección sintética", "ubigeo":"150101",
            "tax_regime":"RMT", "verification_confirmed":True, "verification_note":"Evidencia sintética",
            "series":[{"document_type":"01", "series":"F123"}, {"document_type":"03", "series":"B123"}]})
    provider = SimpleNamespace(check_connection=lambda kind, series: {
        "lastNumber":"00000004" if kind == "01" else None,
        "suggestedNumber":"00000005" if kind == "01" else "00000001"})
    return record, settings, provider


def test_read_only_then_enrollment_and_retry(candidate):
    record, settings, provider = candidate
    with SessionLocal.begin() as db:
        assert enroll(db, record, settings, provider, apply=False) == "SCOPE_AND_NUMBERING_VERIFIED"
        assert db.scalar(select(func.count()).select_from(FiscalIssuer)) == 0
        assert enroll(db, record, settings, provider, apply=True) == "ENROLLED_ISSUANCE_PAUSED"
    with SessionLocal.begin() as db:
        assert enroll(db, record, settings, provider, apply=True) == "ALREADY_ENROLLED"
        assert db.scalar(select(func.count()).select_from(FiscalTaxProfile)) == 1
        assert dict(db.execute(select(FiscalSeries.series, FiscalSeries.last_number)).all()) == {"F123":4, "B123":0}


def test_conflicting_number_does_not_enroll_either_series(candidate):
    record, settings, provider = candidate
    record.reviewed_last_numbers["B123"] = 9
    with SessionLocal.begin() as db:
        with pytest.raises(ValueError, match="DIFFERS_FROM_ISSUER_RECORDS"):
            enroll(db, record, settings, provider, apply=True)
        assert db.scalar(select(func.count()).select_from(FiscalSeries)) == 0
        assert db.scalar(select(func.count()).select_from(FiscalIssuer)) == 0


def test_wrong_branch_does_not_contact_provider(candidate):
    record, settings, provider = candidate
    record.branch_slug = "wrong-branch"
    provider.check_connection = lambda *args: pytest.fail("No provider calls outside the selected scope")
    with SessionLocal.begin() as db, pytest.raises(ValueError, match="POS_SCOPE_MISMATCH"):
        enroll(db, record, settings, provider, apply=True)
