"""Owner verification and storage use synthetic scoped identities and a mock provider."""
from dataclasses import replace
from importlib import import_module
from types import SimpleNamespace

from alembic.migration import MigrationContext
from alembic.operations import Operations
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.pool import NullPool

from app.auth import get_current_user
from app.database import SessionLocal, engine
from app.fiscal import api, service, worker
from app.fiscal.config import FiscalSettings, PILOT_RUC
from app.fiscal.models import FiscalDocument, FiscalJob, FiscalSeries
from app.fiscal.security import issuer_credentials
from app.fiscal.transport import ApiSunatClient
from app.models import AuditEvent
from scripts.enroll_fiscal_pilot import enrollment_credentials
from test_fiscal_core import actor
from test_fiscal_pilot import pilot


ENDPOINT = "/api/v1/fiscal/link"


def test_additive_migration_keeps_existing_issuer_and_enables_environment_fallback():
    version = import_module("migrations.versions.20261129_0034_fiscal_owner_link")
    temporary = create_engine(engine.url, poolclass=NullPool)
    with temporary.begin() as db:
        # A connection-local table shadows the test fixture's table on both supported engines.
        db.execute(text("CREATE TEMPORARY TABLE fiscal_issuers (id INTEGER PRIMARY KEY, provider_persona_id VARCHAR(100))"))
        db.execute(text("INSERT INTO fiscal_issuers VALUES (1, 'persona_synthetic')"))
        with Operations.context(MigrationContext.configure(db)):
            version.upgrade()
        assert db.execute(text("SELECT provider_persona_id, provider_token_ciphertext, provider_link_checked_at "
                               "FROM fiscal_issuers")).one() == ("persona_synthetic", None, None)


@pytest.fixture
def link(pilot, actor, monkeypatch):
    app = FastAPI()
    app.include_router(api.router)
    paused = replace(pilot[0], production_issuance_enabled=False)
    monkeypatch.setattr(FiscalSettings, "from_env", classmethod(lambda cls: paused))
    monkeypatch.setenv("FISCAL_PILOT_LINK_KEY", Fernet.generate_key().decode())
    state = SimpleNamespace(owner=actor, user=actor, calls=[], response={}, settings=paused,
        form={"environment": "production", "persona_id": "persona_synthetic", "confirmed_ruc": PILOT_RUC,
              "persona_token": "PRD_private_synthetic_owner_token", "boleta_series": "B001", "factura_series": "F001"})
    app.dependency_overrides[get_current_user] = lambda: state.user
    def provider(client, method, path, *, json):
        assert method == "POST" and path == "/personas/lastDocument"
        assert json["personaToken"] == state.form["persona_token"]
        state.calls.append((json["type"], json["serie"]))
        return {"production": True, "personaId": json["personaId"], "type": json["type"], "serie": json["serie"],
                "lastNumber": None, "suggestedNumber": "00000001", **state.response}
    monkeypatch.setattr(ApiSunatClient, "_json", provider)
    with TestClient(app) as state.client:
        yield state


@pytest.mark.parametrize("login", ["pin", "email"])
def test_owner_links_verified_series_durably_while_paused(link, monkeypatch, login, caplog):
    if login == "email":
        link.user = replace(link.owner, staff_member_id=None, device_id=None, verified_account_session=True)
    before = link.client.get(ENDPOINT, params={"environment": "production"}).json()
    assert before["configured"] and before["checked_at"] is None and not before["issuance_enabled"]
    with SessionLocal.begin() as db:
        # A local reservation may be ahead of APISUNAT when the owner verifies the link.
        db.scalar(select(FiscalSeries).where(FiscalSeries.series == "F001")).last_number = 8
    reply = link.client.put(ENDPOINT, json=link.form)
    assert reply.status_code == 200 and reply.headers["cache-control"] == "no-store"
    assert reply.json()["checked_at"] and reply.json()["configured"] and not reply.json()["issuance_enabled"]
    assert sorted(link.calls) == [("01", "F001"), ("03", "B001")]
    token = link.form["persona_token"]
    assert token not in reply.text and "persona_id" not in reply.text and token not in caplog.text
    monkeypatch.delenv("FISCAL_PILOT_PERSONA_TOKEN")
    with SessionLocal() as db:
        issuer = service.issuer_for(db, link.owner)
        assert issuer.provider_token_ciphertext and token.encode() not in issuer.provider_token_ciphertext
        assert issuer_credentials(issuer).persona_token == token
        assert enrollment_credentials(db, link.settings, issuer.provider_persona_id).persona_token == token
        doc = SimpleNamespace(environment="production", business_id=issuer.business_id, branch_id=issuer.branch_id,
                              ruc=issuer.ruc, issuer_id=issuer.id)
        assert worker._provider(doc, link.settings, issuer=issuer).credentials.persona_token == token
        assert api.pilot_ready(replace(link.settings, production_issuance_enabled=True), issuer)
        assert db.scalar(select(FiscalSeries.last_number).where(FiscalSeries.series == "F001")) == 8
        event = db.scalars(select(AuditEvent).where(AuditEvent.action == "fiscal.provider_link.verified")).one()
        assert event.actor_id == link.owner.user_id and event.payload == {"environment": "production"}
        assert db.scalar(select(FiscalDocument.id)) is None and db.scalar(select(FiscalJob.id)) is None
    assert link.client.get(ENDPOINT).json() == reply.json()


@pytest.mark.parametrize("role", ["cashier", "waiter", "manager", "administrator", "superadmin"])
def test_staff_cannot_read_or_write_owner_link(link, role):
    for logged_in_by_email in (False, True):
        link.user = replace(link.owner, role=role, roles=(role,), device_id=None if logged_in_by_email else 3,
                            verified_account_session=logged_in_by_email)
        assert link.client.get(ENDPOINT).status_code == 403
        assert link.client.put(ENDPOINT, json=link.form).status_code == 403
    assert not link.calls


def test_scope_and_form_fail_before_contacting_provider_without_echo(link, tenant):
    link.user = replace(link.owner, business_id=tenant["other_business_id"], branch_id=tenant["other_branch_id"])
    assert link.client.get(ENDPOINT).status_code == 404
    assert link.client.put(ENDPOINT, json=link.form).status_code == 404
    link.user = link.owner
    for changes, code in [({"branch_id": 2}, 422), ({"persona_id": "another_synthetic"}, 422),
                          ({"confirmed_ruc": "20111111111"}, 422), ({"factura_series": "F999"}, 409),
                          ({"environment": "development"}, 422), ({"persona_token": "DEV_private_synthetic"}, 422)]:
        reply = link.client.put(ENDPOINT, json={**link.form, **changes})
        assert reply.status_code == code and link.form["persona_token"] not in reply.text
    invalid = link.client.put(ENDPOINT, content='{"persona_token":"' + link.form["persona_token"],
                              headers={"content-type": "application/json"})
    assert invalid.status_code == 422 and link.form["persona_token"] not in invalid.text
    assert not link.calls


@pytest.mark.parametrize("provider_error,code", [
    ({"ruc": "20111111111"}, 422), ({"production": False}, 502), ({"personaId": "other_synthetic"}, 502),
    ({"lastNumber": "00000001", "suggestedNumber": "00000002"}, 409),
    ({"lastNumber": "00000001", "suggestedNumber": "00000005"}, 409)])
def test_failed_verification_preserves_previous_link_and_numbering(link, provider_error, code):
    assert link.client.put(ENDPOINT, json=link.form).status_code == 200
    original = dict(link.form)
    link.form["persona_token"] = "PRD_replacement_synthetic_token"
    link.response = provider_error
    assert link.client.put(ENDPOINT, json=link.form).status_code == code
    with SessionLocal() as db:
        issuer = service.issuer_for(db, link.owner)
        assert issuer_credentials(issuer).persona_token == original["persona_token"]
        assert all(n == 0 for n in db.scalars(select(FiscalSeries.last_number)))


def test_corrupt_ciphertext_or_wrong_key_cannot_reactivate_environment_fallback(link, monkeypatch):
    assert link.client.put(ENDPOINT, json=link.form).status_code == 200
    # Even with a functioning environmental credential, an unreadable linked record must fail closed.
    monkeypatch.setenv("FISCAL_PILOT_LINK_KEY", Fernet.generate_key().decode())
    assert not link.client.get(ENDPOINT).json()["configured"]
    with SessionLocal() as db:
        issuer = service.issuer_for(db, link.owner)
        with pytest.raises(ValueError, match="FISCAL_LINK_CREDENTIAL_UNAVAILABLE"):
            issuer_credentials(issuer)
    monkeypatch.delenv("FISCAL_PILOT_LINK_KEY")
    assert link.client.put(ENDPOINT, json=link.form).status_code == 503
