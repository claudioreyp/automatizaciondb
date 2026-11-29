from types import SimpleNamespace
from dataclasses import replace
import json
from unittest.mock import MagicMock

import httpx
import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import func, select

from app.database import SessionLocal
from app.fiscal.config import FiscalSettings, PILOT_RUC
from app.fiscal.models import FiscalDocument, FiscalIssuer, FiscalJob, FiscalSeries, FiscalTaxProfile
from app.fiscal.transport import ApiSunatClient, ProviderError
from scripts.enroll_fiscal_pilot import Enrollment, enroll
from scripts import isolated_pilot


@pytest.mark.parametrize("issuing", [False, True])
def test_predeploy_migrates_only_while_paused(monkeypatch, issuing):
    settings = FiscalSettings(enabled=True, production_scope=(1, 1), production_issuance_enabled=issuing)
    monkeypatch.setattr(FiscalSettings, "from_env", lambda: settings)
    prepare = MagicMock()
    monkeypatch.setattr(isolated_pilot, "prepare", prepare)
    isolated_pilot.predeploy()
    prepare.assert_called_once_with(migrate=not issuing)


@pytest.mark.parametrize("revision_state", ["current", "outdated", "empty", "multiple"])
def test_enabled_predeploy_checks_scope_and_single_head_read_only(monkeypatch, revision_state):
    settings = FiscalSettings(enabled=True, production_scope=(1, 1), production_issuance_enabled=True)
    monkeypatch.setattr(FiscalSettings, "from_env", lambda: settings)
    engine = MagicMock()
    engine.url.database = engine.url.username = isolated_pilot.DATABASE
    monkeypatch.setattr(isolated_pilot, "engine", engine)
    connection = engine.begin.return_value.__enter__.return_value
    check_database, check_scope = MagicMock(), MagicMock()
    monkeypatch.setattr(isolated_pilot, "check_database", check_database)
    monkeypatch.setattr(isolated_pilot, "check_scope", check_scope)
    head = ScriptDirectory.from_config(Config("alembic.ini")).get_current_head()
    revisions = {"current": [head], "outdated": ["earlier"], "empty": [], "multiple": [head, "other"]}
    connection.execute.return_value.scalars.return_value.all.return_value = revisions[revision_state]
    if revision_state == "current":
        assert isolated_pilot.predeploy() is None
    else:
        with pytest.raises(RuntimeError, match="PILOT_SCHEMA_UPGRADE_REQUIRED"):
            isolated_pilot.predeploy()
    assert [str(call.args[0]) for call in connection.execute.call_args_list] == [
        "SET TRANSACTION READ ONLY", "SELECT version_num FROM alembic_version"]
    check_database.assert_called_once_with(connection)
    check_scope.assert_called_once_with(connection, allow_empty=False)
    with pytest.raises(RuntimeError, match="PILOT_SCOPE_OR_PAUSE_REQUIRED"):
        isolated_pilot.prepare(migrate=True)
    engine.begin.assert_called_once()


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


@pytest.fixture
def deployment(candidate, monkeypatch, tmp_path):
    record, settings, _ = candidate
    assert settings.production_scope == (1, 1)
    path = tmp_path / "private-profile.json"
    monkeypatch.setattr(isolated_pilot, "PROFILE_FILE", path)
    monkeypatch.delenv("FISCAL_PILOT_VERIFY_SERIES", raising=False)
    monkeypatch.setenv("FISCAL_PILOT_PERSONA_ID", record.persona_id)
    monkeypatch.setenv("FISCAL_PILOT_PERSONA_TOKEN", "PRD_fixture_for_local_mock_only")
    requests = []
    def reply(request):
        requests.append(request.url.path)
        assert request.url.path == "/personas/lastDocument"
        body = json.loads(request.content)
        last = "00000004" if body["type"] == "01" else None
        return httpx.Response(200, json={"production": True, "personaId": body["personaId"],
            "type": body["type"], "serie": body["serie"], "lastNumber": last,
            "suggestedNumber": "00000005" if last else "00000001", "privateExtra": "must_not_be_logged"})
    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        monkeypatch.setattr(isolated_pilot, "ApiSunatClient",
            lambda credentials, settings: ApiSunatClient(credentials, settings=settings, client=client))
        yield record, settings, path, requests


def test_predeploy_skips_absent_file_or_checks_two_series_without_enrollment(deployment, monkeypatch):
    record, settings, path, requests = deployment
    with SessionLocal.begin() as db:
        assert isolated_pilot.fiscal_setup(db, settings) is None
        assert not requests
        monkeypatch.setenv("FISCAL_PILOT_VERIFY_SERIES", "F901,B901")
        path.write_text(record.model_dump_json(), encoding="utf-8")
        evidence = json.loads(isolated_pilot.fiscal_setup(db, settings))
        assert evidence == {"environment": "production", "numbering": [
            {"series": "F901", "lastNumber": "00000004", "suggestedNumber": "00000005"},
            {"series": "B901", "lastNumber": None, "suggestedNumber": "00000001"}]}
        assert requests == ["/personas/lastDocument"] * 2
        assert db.scalar(select(FiscalIssuer.id)) is None and db.scalar(select(FiscalSeries.id)) is None
        with pytest.raises(ValueError, match="PAUSE_REQUIRED"):
            isolated_pilot.fiscal_setup(db, replace(settings, production_issuance_enabled=True))
        assert len(requests) == 2


@pytest.mark.parametrize("verification", [None, "off"])
def test_predeploy_enrolls_once_and_checks_profile_without_touching_reservations(deployment, monkeypatch, verification):
    record, settings, path, requests = deployment
    if verification:
        monkeypatch.setenv("FISCAL_PILOT_VERIFY_SERIES", verification)
    path.write_text(record.model_dump_json(), encoding="utf-8")
    with SessionLocal.begin() as db:
        assert isolated_pilot.fiscal_setup(db, settings) == "ENROLLED_ISSUANCE_PAUSED"
        invoice_series = db.scalar(select(FiscalSeries).where(FiscalSeries.document_type == "01"))
        assert invoice_series.last_number == 4
        invoice_series.last_number = 6
    with SessionLocal.begin() as db:
        assert isolated_pilot.fiscal_setup(db, settings) == "ALREADY_ENROLLED"
        assert db.scalar(select(FiscalSeries.last_number).where(FiscalSeries.document_type == "01")) == 6
        assert db.scalar(select(func.count()).select_from(FiscalTaxProfile)) == 1
        assert db.scalar(select(FiscalDocument.id)) is None and db.scalar(select(FiscalJob.id)) is None
        record.profile.address = "Otra dirección"
        path.write_text(record.model_dump_json(), encoding="utf-8")
        with pytest.raises(ValueError, match="CONFIGURED_DIFFERENTLY"):
            isolated_pilot.fiscal_setup(db, settings)
        assert len(requests) == 2


def test_predeploy_failing_second_lookup_leaves_ledger_empty(deployment, monkeypatch, capsys):
    record, settings, path, _ = deployment
    path.write_text(record.model_dump_json(), encoding="utf-8")
    def fail_series(self, kind, series):
        if kind == "01":
            return {"lastNumber": "00000004", "suggestedNumber": "00000005"}
        raise ProviderError("PROVIDER_IDENTITY_MISMATCH", provider_response={"personaToken": "must_not_be_logged"})
    monkeypatch.setattr(ApiSunatClient, "check_connection", fail_series)
    with pytest.raises(ProviderError), SessionLocal.begin() as db:
        isolated_pilot.fiscal_setup(db, settings)
    with SessionLocal.begin() as db:
        assert db.scalar(select(FiscalIssuer.id)) is None and db.scalar(select(FiscalSeries.id)) is None
    assert "must_not_be_logged" not in str(capsys.readouterr())
