"""Isolated multi-restaurant issuance and development samples. No live endpoints."""
from dataclasses import replace
from decimal import Decimal
import json

from cryptography.fernet import Fernet
import httpx
import pytest
from sqlalchemy import func, select

from app.database import SessionLocal
from app.errors import CodedHTTPException
from app.fiscal import api, service, worker
from app.fiscal.config import FiscalSettings
from app.fiscal.development_sample import build_sample
from app.fiscal.models import FiscalDocument, FiscalJob, FiscalSeries
from app.fiscal.security import commercial_link_cipher, issuer_credentials
from app.fiscal.transport import ApiSunatClient, ProviderError
from app.models import Order, Payment
from test_fiscal_core import actor, add_sale, preview_request, reserve, settings_body


@pytest.fixture
def commercial(monkeypatch, tmp_path):
    settings = FiscalSettings(enabled=True, commercial=True, production_issuance_enabled=True, root=tmp_path)
    monkeypatch.setattr(FiscalSettings, "from_env", classmethod(lambda cls: settings))
    monkeypatch.setenv("FISCAL_COMMERCIAL_ENABLED", "true")
    monkeypatch.setenv("FISCAL_COMMERCIAL_LINK_KEY", Fernet.generate_key().decode())
    return settings


def profile(db, actor, regime="RMT"):
    service.save_settings(db, actor, settings_body(environment="production", tax_regime=regime,
                          ruc="10000000001" if regime == "NRUS" else "20100070970", series=[]))
    return service.issuer_for(db, actor)


def credential(db, issuer, environment="production"):
    persona = f"synthetic_{issuer.id}_{environment}"
    token = ("PRD_" if environment == "production" else "DEV_") + persona
    encrypted = commercial_link_cipher(issuer, environment, persona).encrypt(token.encode())
    if environment == "development":
        issuer.development_persona_id, issuer.development_token_ciphertext = persona, encrypted
    else:
        issuer.provider_persona_id, issuer.provider_token_ciphertext = persona, encrypted
    for kind in service.allowed_types(issuer):
        db.add(FiscalSeries(issuer_id=issuer.id, environment=environment, ruc=issuer.ruc, document_type=kind,
                            series="F001" if kind == "01" else "B001", last_number=4))
    db.flush()


@pytest.mark.parametrize(("regime", "kind"), [("NRUS", "03"), ("RER", "01"), ("RMT", "01"), ("GENERAL", "01")])
def test_sale_scopes_credentials_numbering_regime_and_retries(commercial, actor, tenant, regime, kind):
    other = replace(actor, business_id=tenant["other_business_id"], branch_id=tenant["other_branch_id"])
    with SessionLocal.begin() as db:
        issuer = profile(db, actor, regime)
        foreign = profile(db, other, "RMT" if regime == "NRUS" else "NRUS")
        credential(db, issuer)
        credential(db, foreign)
        order_id = add_sale(db, tenant).id
        buyer = {} if kind == "03" else {"document_type": "RUC", "document_number": "20100070970",
                                           "name": "Cliente sintético"}
        if regime == "NRUS":
            with pytest.raises(CodedHTTPException) as denied:
                service.prepare_preview(db, actor, preview_request(order_id, document_type="01"))
            assert denied.value.code == "DOCUMENT_NOT_ALLOWED_FOR_REGIME"
        doc, intent = reserve(db, actor, order_id, document_type=kind, customer=buyer)
        assert doc.number == 5 and doc.ruc == issuer.ruc
        assert api.sales_profile(actor, db)["issuer"]["ruc"] == doc.snapshot["issuer"]["ruc"]
        assert service.create_document(db, actor, intent, "fiscal-once").id == doc.id
        assert db.scalar(select(func.count()).select_from(FiscalJob)) == 1
        assert doc.snapshot["delivery_fee"] == "5.00"
        body = worker._body(doc)
        assert body["cbc:InvoiceTypeCode"]["_attributes"]["listID"] == ("0113" if regime == "NRUS" else "0101")
        assert body["cac:InvoiceLine"][-1]["cbc:InvoicedQuantity"]["_attributes"]["unitCode"] == "ZZ"
        provider = worker._provider(doc, commercial, issuer=issuer)
        assert provider.issuer_ruc == issuer.ruc and provider.credentials == issuer_credentials(issuer)
        with pytest.raises(ProviderError) as mismatch:
            worker._provider(doc, commercial, issuer=foreign)
        assert mismatch.value.not_sent
        with pytest.raises(CodedHTTPException):
            service.scoped_document(db, other, doc.id)
        with pytest.raises(ProviderError) as different_ruc:
            provider.send_bill(foreign.ruc + doc.file_name[11:], body, contract_verified=True)
        assert different_ruc.value.not_sent


def test_development_samples_never_reserve_or_use_production(commercial, actor):
    with SessionLocal.begin() as db:
        issuer = profile(db, actor)
        credential(db, issuer)
        with pytest.raises(CodedHTTPException) as no_dev:
            build_sample(db, actor, commercial)
        assert no_dev.value.code == "DEVELOPMENT_LINK_REQUIRED"
        credential(db, issuer, "development")
        for kind in ("01", "03"):
            sample = build_sample(db, actor, commercial, kind)
            assert sample["series"] == ("F001" if kind == "01" else "B001")
            assert [row["total"] for row in sample["items"]] == ["10.00", "5.00"]
            assert Decimal(sample["taxable_base"]) + Decimal(sample["tax_amount"]) == Decimal("15.00")
        for model in (FiscalDocument, FiscalJob, Order, Payment):
            assert db.scalar(select(func.count()).select_from(model)) == 0
        assert set(db.scalars(select(FiscalSeries.last_number))) == {4}
        client = httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail("Unexpected API request")))
        with client:
            dev = ApiSunatClient(issuer_credentials(issuer, "development"), settings=commercial, client=client)
            with pytest.raises(ProviderError) as blocked:
                dev.send_bill(f"{issuer.ruc}-01-F001-00000005", {"example": True}, contract_verified=True)
            assert blocked.value.not_sent


def test_send_does_not_overtake_lower_reserved_number(commercial, actor, tenant):
    with SessionLocal.begin() as db:
        issuer = profile(db, actor)
        credential(db, issuer)
        sales = [add_sale(db, tenant, number=f"SYN-{n}").id for n in (1, 2, 3)]
        first, _ = reserve(db, actor, sales[0], key="first-order")
        second, _ = reserve(db, actor, sales[1], key="second-order")
        invoice, _ = reserve(db, actor, sales[2], key="invoice-order", document_type="01",
                             customer={"document_type": "RUC", "document_number": "20100070970", "name": "Muestra"})
        assert second.number == first.number + 1
        first_id, invoice_id = first.id, invoice.id
    claim = worker.claim_job(SessionLocal, commercial)
    assert claim[-1] == first_id
    assert worker.claim_job(SessionLocal, commercial)[-1] == invoice_id
    assert worker.claim_job(SessionLocal, commercial) is None


def test_pause_keeps_polling_submitted_commercial_sale_once(commercial, actor, tenant):
    with SessionLocal.begin() as db:
        issuer = profile(db, actor)
        credential(db, issuer)
        row, _ = reserve(db, actor, add_sale(db, tenant).id)
        document_id, filename, persona = row.id, row.file_name, issuer.provider_persona_id
    calls = []

    def reply(request):
        calls.append(request.url.path)
        if request.url.path == "/personas/lastDocument":
            return httpx.Response(200, json={"production": True, "personaId": persona, "type": "03",
                "serie": "B001", "lastNumber": "00000004", "suggestedNumber": "00000005"})
        if request.url.path == "/personas/v1/sendBill":
            payload = json.loads(request.content)
            assert payload["personaId"] == persona and payload["fileName"] == filename
            return httpx.Response(200, json={"status": "PENDIENTE", "documentId": "synthetic_fiscal_5"})
        assert request.url.path == "/documents/synthetic_fiscal_5/getById"
        return httpx.Response(200, json={"status": "ACEPTADO", "production": True,
            "personaId": persona, "fileName": filename})

    with httpx.Client(transport=httpx.MockTransport(reply)) as network:
        assert worker.run_once(SessionLocal, settings=commercial, http_client=network)
        with SessionLocal() as db:
            assert db.get(FiscalDocument, document_id).local_status == "pending"
        assert worker.run_once(SessionLocal, settings=replace(commercial, production_issuance_enabled=False),
                               http_client=network)
    with SessionLocal() as db:
        assert db.get(FiscalDocument, document_id).provider_status == "ACEPTADO"
        assert db.scalar(select(FiscalJob.kind)) == "artifacts"
    assert calls == ["/personas/lastDocument", "/personas/v1/sendBill", "/documents/synthetic_fiscal_5/getById"]


@pytest.mark.parametrize(("default", "delivery"), [("20", "20"), ("10", "30"), ("10", "20")])
def test_unmapped_commercial_tax_settings_rejected_before_enrollment(commercial, actor, default, delivery):
    with SessionLocal.begin() as db, pytest.raises(CodedHTTPException) as rejected:
        service.save_settings(db, actor, settings_body(environment="production", series=[],
            default_affectation=default, default_tax_rate="18" if default == "10" else "0",
            tax_profiles={"delivery": {"affectation": delivery, "tax_rate": "0"}}))
    assert rejected.value.code == "FISCAL_TREATMENT_UNSUPPORTED"


def test_nrus_deactivates_invoice_series_preserving_history_and_number(commercial, actor):
    with SessionLocal.begin() as db:
        issuer = profile(db, actor)
        credential(db, issuer)
        credential(db, issuer, "development")
        for regime in ("NRUS", "RER"):
            service.save_settings(db, actor, settings_body(expected_version=issuer.version, environment="production",
                                  tax_regime=regime, ruc=issuer.ruc, series=[]))
            rows = list(db.scalars(select(FiscalSeries).where(FiscalSeries.issuer_id == issuer.id)))
            assert len(rows) == 4
            assert all(row.last_number == 4 and row.enabled == (row.document_type == "03") for row in rows)


def test_targeted_promotion_keeps_its_product_and_delivery_amount(commercial, actor, tenant):
    with SessionLocal.begin() as db:
        issuer = profile(db, actor)
        credential(db, issuer)
        order = add_sale(db, tenant)
        order.promotion_discount = Decimal("2.00")
        order.items[0].promotion_discount = Decimal("2.00")
        db.flush()
        doc, _ = reserve(db, actor, order.id)
        lines = doc.snapshot["items"]
        assert [line["discount"] for line in lines] == ["2.00", "0.00", "0.00"]
        assert [line["total"] for line in lines] == ["10.00", "8.00", "5.00"]
        assert doc.snapshot["total"] == "23.00"
