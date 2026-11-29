"""Exercise the production branch using synthetic receipts and a mock HTTP provider only."""
from dataclasses import replace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.api import restaurant_context
from app.auth import AuthContext, get_current_user
from app.database import SessionLocal
from app.errors import CodedHTTPException
from app.fiscal import api, service, worker
from app.fiscal.artifacts import read_artifact
from app.fiscal.config import FiscalSettings, PILOT_RUC
from app.fiscal.identity import lookup_buyer_ruc
from app.fiscal.models import FiscalArtifact, FiscalDocument, FiscalJob, FiscalSeries
from app.fiscal.schemas import DocumentInput
from app.fiscal.security import production_credentials
from app.fiscal.transport import ApiSunatClient, BillSubmission, ProviderError
from app.fiscal.thermal_receipts import freeze_presentation
from app.models import CashRegister, CashSession, Membership, Order, Payment
from test_auth_tokens import clear_key_client_cache, signed_token
from test_fiscal_core import actor, add_sale, preview_request, reserve, settings_body


@pytest.fixture
def pilot(actor, tenant, monkeypatch):
    settings = FiscalSettings(enabled=True, production_scope=(actor.business_id, actor.branch_id),
                              production_issuance_enabled=True)
    monkeypatch.setattr(FiscalSettings, "from_env", classmethod(lambda cls: settings))
    monkeypatch.setenv("FISCAL_PILOT_PERSONA_ID", "persona_synthetic")
    monkeypatch.setenv("FISCAL_PILOT_PERSONA_TOKEN", "PRD_exclusively_synthetic_for_a_unit_test")
    configuration = settings_body(environment="production", ruc=PILOT_RUC, tax_regime="RMT",
        series=[{"document_type": "03", "series": "B001"}, {"document_type": "01", "series": "F001"}])
    with SessionLocal.begin() as db:
        service.save_settings(db, actor, configuration)
        issuer = service.issuer_for(db, actor)
        issuer.provider_persona_id = "persona_synthetic"
        order_id = add_sale(db, tenant).id
    return settings, order_id, configuration


@pytest.mark.parametrize("database_scheme", ["postgres", "postgresql", "postgresql+psycopg2"])
def test_pilot_configuration_requires_production_environment_and_a_valid_database(monkeypatch, database_scheme):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("FISCAL_PILOT_ENABLED", "true")
    monkeypatch.delenv("FISCAL_LOCAL_ENABLED", raising=False)
    monkeypatch.setenv("FISCAL_PILOT_BUSINESS_ID", "1")
    monkeypatch.setenv("FISCAL_PILOT_BRANCH_ID", "2")
    monkeypatch.setenv("DATABASE_URL", "not-a-url")
    with pytest.raises(ValueError, match="INVALID_CONFIGURATION"):
        FiscalSettings.from_env()
    monkeypatch.setenv("DATABASE_URL", f"{database_scheme}://synthetic@127.0.0.1:1/offline")
    monkeypatch.delenv("FISCAL_PILOT_ISSUANCE_ENABLED", raising=False)
    assert FiscalSettings.from_env().production_scope == (1, 2)
    assert not FiscalSettings.from_env().production_issuance_enabled
    monkeypatch.setenv("ENVIRONMENT", "development")
    with pytest.raises(ValueError, match="REQUIRES_PRODUCTION"):
        FiscalSettings.from_env()


def test_pilot_user_cannot_edit_issuer_or_add_notes(pilot, actor):
    _, sale, configuration = pilot
    with SessionLocal() as db:
        with pytest.raises(CodedHTTPException, match="alta del piloto"):
            api.put_settings(configuration, actor, db)
        with pytest.raises(CodedHTTPException) as missing_buyer:
            service.prepare_preview(db, actor, preview_request(sale))
        assert missing_buyer.value.code == "FISCAL_PILOT_BUYER_REQUIRED"
        with pytest.raises(CodedHTTPException) as note:
            service.prepare_preview(db, actor, preview_request(sale, document_type="07", original_document_id="synthetic",
                                    reason="Anulación de prueba", adjustment_amount="23.00"))
        assert note.value.code == "DOCUMENT_NOT_ALLOWED_FOR_REGIME"
        assert api.sales_profile(actor, db)["production_enabled"]
        issuer = service.issuer_for(db, actor)
        issuer.tax_regime = "NRUS"
        profile = api.sales_profile(actor, db)
        assert not profile["configured"] and not profile["production_preview_enabled"]
        assert not db.scalar(select(FiscalJob.id))


@pytest.mark.parametrize("role", ["owner", "administrator"])
def test_verified_restaurant_account_can_review_without_pin(pilot, tenant, monkeypatch, signed_token, role):
    settings, sale, _ = pilot
    paused = replace(settings, production_issuance_enabled=False)
    monkeypatch.setenv("FISCAL_PILOT_ENABLED", "true")
    monkeypatch.setattr(FiscalSettings, "from_env", classmethod(lambda cls: paused))
    business, branch = settings.production_scope
    with SessionLocal.begin() as db:
        db.add(Membership(auth_user_id="test-user", business_id=business, role=role, full_name="Nombre de la cuenta"))
        db.add(Membership(auth_user_id="test-user", business_id=tenant["other_business_id"],
                          role=role, full_name="Otro nombre"))
    app = FastAPI()
    app.get("/context")(restaurant_context)
    app.include_router(api.router)
    root = "/api/v1/fiscal"
    headers = {"Authorization": f"Bearer {signed_token()}", "X-Business-Id": str(business)}
    buyer = {"document_type": "RUC", "document_number": "20100070970", "name": "Cliente de muestra"}
    intent = preview_request(sale, document_type="01", customer=buyer).model_dump(mode="json")
    with TestClient(app, headers=headers) as client:
        response = client.get("/context")
        assert response.status_code == 200, response.text
        context = response.json()
        assert context["fiscal_sales_enabled"] and context["fiscal_pilot_branch_id"] == branch
        assert not context.get("fiscal_management_enabled")
        assert bool(context.get("fiscal_link_enabled")) is (role == "owner")
        client.headers["X-Branch-Id"] = str(branch)
        assert client.get(root + "/link").status_code == (200 if role == "owner" else 403)
        profile = client.get(root + "/sales-profile").json()
        assert profile["production_preview_enabled"] and not profile["production_enabled"]
        assert {row["series"] for row in profile["issuer"]["series"]} == {"B001", "F001"}
        review = client.post(root + "/previews", json=intent)
        assert review.status_code == 200 and review.json()["snapshot"]["total"] == "23.00"
        assert client.get(root + "/sales-grants").status_code == 403
        assert client.put(root + "/settings", json=settings_body().model_dump(mode="json")).status_code == 403
        assert client.get(root + "/sales-profile", headers={"X-Dev-Auth": "unused"}).status_code == 403
        assert client.get(root + "/sales-profile", headers={"X-Integration-Token": "unused"}).status_code == 403
        assert client.get(root + "/sales-profile", headers={"X-Branch-Id": str(tenant["other_branch_id"])}).status_code == 403
        other = {"X-Business-Id": str(tenant["other_business_id"]), "X-Branch-Id": str(tenant["other_branch_id"])}
        assert not client.get("/context", headers=other).json().get("fiscal_pilot_enabled")
        assert client.get(root + "/sales-profile", headers=other).status_code == 404
    with SessionLocal() as db:
        user = AuthContext("test-user", role, business, branch, verified_account_session=True)
        seller = freeze_presentation(db, user, sale, "01")
        assert seller["seller"] == "Nombre de la cuenta" and seller["staff_member_id"] is None
        assert not db.scalar(select(FiscalDocument.id)) and not db.scalar(select(FiscalJob.id))


@pytest.mark.parametrize("login", ["email", "pin"])
def test_collection_role_is_limited_to_its_orders_and_registers(pilot, tenant, login):
    settings, sale, _ = pilot
    business, branch = settings.production_scope
    cashier = AuthContext("cashier", "cashier", business, branch, staff_member_id=19,
        verified_account_session=login == "email", device_id=2 if login == "pin" else None,
        cash_register_ids=(tenant["register_id"],), roles=("cashier", "waiter"))
    current = cashier
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[get_current_user] = lambda: current
    root = "/api/v1/fiscal"
    with TestClient(app) as client:
        assert client.get(root + "/sales-profile").status_code == 200
        assert client.get(root + "/settings").status_code == 403
        assert client.get(root + "/documents", params={"order_id": sale}).status_code == 200
        with SessionLocal.begin() as db:
            other = CashRegister(business_id=business, branch_id=branch, name="Otra caja")
            db.add(other)
            db.flush()
            db.get(Order, sale).checkout_register_id = other.id
            other_id = other.id
        assert client.get(root + "/documents", params={"order_id": sale}).status_code == 404
        with SessionLocal.begin() as db:
            db.get(Order, sale).checkout_register_id = None
            period = CashSession(business_id=business, branch_id=branch, register_id=other_id, opened_by="test")
            db.add(period)
            db.flush()
            db.scalar(select(Payment).where(Payment.order_id == sale)).cash_session_id = period.id
        assert client.get(root + "/documents", params={"order_id": sale}).status_code == 404
        current = replace(cashier, cash_register_ids=())
        assert client.get(root + "/sales-profile").status_code == 403
        for role in ("kitchen", "waiter", "dispatcher", "sales_analyst"):
            current = replace(cashier, role=role, roles=(role,))
            assert client.get(root + "/sales-profile").status_code == 403
        current = replace(cashier, verified_account_session=False, device_id=None)
        assert client.get(root + "/sales-profile", headers={"Authorization": "Bearer client-label"}).status_code == 403


def test_platform_administrator_has_pilot_sales_only_in_selected_scope(pilot, tenant, monkeypatch, signed_token):
    settings, sale, _ = pilot
    business, branch = settings.production_scope
    monkeypatch.setenv("FISCAL_PILOT_ENABLED", "true")
    with SessionLocal.begin() as db:
        db.add(Membership(auth_user_id="test-user", role="superadmin", full_name="Administrador de prueba"))
    app = FastAPI()
    app.get("/context")(restaurant_context)
    app.include_router(api.router)
    headers = {"Authorization": f"Bearer {signed_token()}"}
    with TestClient(app, headers=headers) as client:
        assert client.get("/api/v1/fiscal/sales-profile").status_code == 404
        client.headers.update({"X-Business-Id": str(business), "X-Branch-Id": str(branch)})
        assert client.get("/api/v1/fiscal/sales-profile").status_code == 200
        assert client.get("/api/v1/fiscal/documents", params={"order_id": sale}).status_code == 200
        assert client.get("/api/v1/fiscal/settings").status_code == 403
        assert not client.get("/context", params={"business_id": tenant["other_business_id"]}).json().get("fiscal_pilot_enabled")
        other = {"X-Business-Id": str(tenant["other_business_id"]), "X-Branch-Id": str(tenant["other_branch_id"])}
        assert client.get("/api/v1/fiscal/sales-profile", headers=other).status_code == 404


def test_paused_invoice_previews_paid_delivery_without_reserving_or_sending(pilot, actor, monkeypatch, tmp_path):
    settings, sale, _ = pilot
    paused = replace(settings, production_issuance_enabled=False)
    monkeypatch.setattr(FiscalSettings, "from_env", classmethod(lambda cls: paused))
    monkeypatch.delenv("FISCAL_PILOT_PERSONA_TOKEN")
    monkeypatch.setenv("FISCAL_PADRON_INDEX", str(tmp_path / "absent.db"))
    request = preview_request(sale, document_type="01", customer={
        "document_type": "RUC", "document_number": "20100070970", "name": "Cliente sintético SAC"})
    with SessionLocal.begin() as db:
        assert lookup_buyer_ruc(db, actor, request.customer.document_number)["status"] == "unavailable"
        for profile in (api.sales_profile(actor, db), api.settings_envelope(db, actor)):
            assert profile["production_preview_enabled"] and not profile["production_enabled"]
        response = api.preview(request, actor, db)
        assert not response["emission_allowed"] and response["issues"][0]["code"] == "FISCAL_PILOT_PAUSED"
        sale_data = response["snapshot"]
        assert sale_data["customer"]["name"] == "Cliente sintético SAC"
        assert sale_data["series"] == "F001" and sale_data["total"] == "23.00"
        assert (sale_data["taxable_base"], sale_data["tax_amount"]) == ("19.49", "3.51")
        delivery = sale_data["items"][-1]
        assert (delivery["description"], delivery["net_amount"], delivery["tax_amount"], delivery["total"]) == (
            "Servicio de entrega", "4.24", "0.76", "5.00")
        intent = DocumentInput.model_validate(request.model_dump() | {"preview_hash": response["preview_hash"]})
        with pytest.raises(CodedHTTPException) as error:
            service.create_document(db, actor, intent, "paused-invoice")
        assert error.value.status_code == 409 and error.value.code == "FISCAL_PILOT_PAUSED"
        assert list(db.scalars(select(FiscalSeries.last_number))) == [0, 0]
        assert not db.scalar(select(FiscalDocument.id)) and not db.scalar(select(FiscalJob.id))
    assert not worker.run_once(SessionLocal, settings=paused)


@pytest.mark.parametrize(("kind", "buyer", "terminal"), [
    ("01", {"document_type": "RUC", "document_number": "20100070970", "name": "Cliente sintético SAC"}, "ACEPTADO"),
    ("03", {"document_type": "DNI", "document_number": "00000001", "name": "Cliente sintético"}, "RECHAZADO"),
])
def test_pilot_reserves_once_pauses_new_sends_and_archives_bytes(pilot, actor, monkeypatch, kind, buyer, terminal):
    settings, sale, _ = pilot
    sent = []
    with SessionLocal.begin() as db:
        doc, intent = reserve(db, actor, sale, document_type=kind, customer=buyer)
        file_name, doc_id = doc.file_name, doc.id
        assert service.create_document(db, actor, intent, "fiscal-once").id == doc_id
    paused = replace(settings, production_issuance_enabled=False)
    assert not worker.run_once(SessionLocal, settings=paused)
    with SessionLocal() as db:
        pending = db.scalar(select(FiscalJob).where(FiscalJob.document_id == doc_id))
        assert (pending.kind, pending.status, pending.attempts) == ("send", "queued", 0)
    assert not worker.run_once(SessionLocal, settings=replace(settings, production_scope=(10, 20)))
    assert not worker.run_once(SessionLocal, settings=FiscalSettings(enabled=True))

    class SyntheticProvider:
        def send_bill(self, name, body, **kwargs):
            assert name == file_name and kwargs["contract_verified"] and body
            sent.append(name)
            return BillSubmission("synthetic_document", "PENDIENTE")

        def get_by_id(self, document_id):
            assert document_id == "synthetic_document"
            return {"status": terminal, "fileName": file_name, "xml": "mock:xml", "cdr": "mock:cdr"}

        def get_pdf(self, document_id, format, name):
            assert terminal == "ACEPTADO" and name == file_name
            return b"%PDF-synthetic"

    monkeypatch.setattr(worker, "download_provider_artifact", lambda url, **kwargs: url.encode())
    factory = lambda document: SyntheticProvider()
    assert worker.run_once(SessionLocal, provider_factory=factory, settings=settings)
    assert worker.run_once(SessionLocal, provider_factory=factory, settings=paused)
    assert worker.run_once(SessionLocal, provider_factory=factory, settings=paused)
    assert not worker.run_once(SessionLocal, provider_factory=factory, settings=paused)
    with SessionLocal() as db:
        doc = db.get(FiscalDocument, doc_id)
        assert sent == [file_name] and doc.provider_status == terminal
        records = list(db.scalars(select(FiscalArtifact).where(FiscalArtifact.document_id == doc_id)))
        assert len(records) == (6 if terminal == "ACEPTADO" else 2)
        for record in records:
            assert record.storage_path == "postgres"
            assert read_artifact(record, paused) == record.content
        assert bool(api.settings_envelope(db, actor).get("first_production_accepted_at")) == (terminal == "ACEPTADO")


@pytest.mark.parametrize("difference", ["environment", "persona", "paused", "wrong_ruc"])
def test_no_send_to_a_mismatched_provider_or_while_paused(pilot, difference):
    settings = replace(pilot[0], production_issuance_enabled=difference != "paused")
    requests = []
    def respond(request):
        requests.append(request.url.path)
        return httpx.Response(200, json={"production": difference != "environment",
            "personaId": "other_persona" if difference == "persona" else "persona_synthetic",
            "type": "03", "serie": "B001", "lastNumber": None, "suggestedNumber": "00000001"})
    with httpx.Client(transport=httpx.MockTransport(respond)) as network:
        provider = ApiSunatClient(production_credentials("persona_synthetic"), settings=settings, client=network)
        ruc = "20100070970" if difference == "wrong_ruc" else PILOT_RUC
        with pytest.raises(ProviderError):
            provider.send_bill(f"{ruc}-03-B001-00000001", {"synthetic": True}, contract_verified=True)
    assert "/personas/v1/sendBill" not in requests
    if difference == "paused":
        assert requests == []
