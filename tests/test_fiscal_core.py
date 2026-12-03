"""Synthetic fiscal ledger tests. No provider, messaging or printer connections."""
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select

from app.auth import AuthContext
from app.database import SessionLocal
from app.errors import CodedHTTPException
from app.fiscal.api import fiscal_human, fiscal_user, router
from app.fiscal import service
from app.fiscal.models import (FiscalArtifact, FiscalConcept, FiscalDocument, FiscalEvent,
                               FiscalIssuer, FiscalJob, FiscalSeries, FiscalTaxProfile)
from app.fiscal.schemas import DocumentInput, PreviewInput, SettingsInput
from app.models import (CashMovement, CashSession, KitchenTicket, Order, OrderItem, OrderPaymentRequest,
                        Payment, PaymentEvidence)


@pytest.fixture
def actor(tenant):
    return AuthContext("fiscal-owner", "owner", tenant["business_id"], tenant["branch_id"],
                       staff_member_id=1, device_id=1, roles=("owner",))


def settings_body(**overrides):
    body = {"expected_version": 0, "environment": "mock", "ruc": "20100070970",
            "legal_name": "Restaurante Sintético SAC", "address": "Calle de prueba 123", "ubigeo": "150101",
            "tax_regime": "GENERAL", "verification_confirmed": True,
            "verification_note": "Configuración sintética confirmada para práctica local",
            "tax_profiles": {"delivery": {"affectation": "10", "tax_rate": "18.00"}},
            "series": [{"document_type": kind, "series": prefix + "001"}
                       for kind, prefix in (("01", "F"), ("03", "B"), ("07", "F"), ("07", "B"), ("08", "F"), ("08", "B"))]}
    body.update(overrides)
    return SettingsInput.model_validate(body)


@pytest.fixture
def configured(actor):
    with SessionLocal.begin() as db:
        service.save_settings(db, actor, settings_body())


def test_noncommercial_settings_still_require_verification_note(actor):
    with SessionLocal.begin() as db, pytest.raises(CodedHTTPException) as exc:
        service.save_settings(db, actor, settings_body(verification_note="F"))
    assert exc.value.code == "TAX_PROFILE_NOTE_REQUIRED"


def add_sale(db, tenant, *, total="23.00", discount="2.00", delivery="5.00", paid=None, number="SYN-1"):
    order = Order(business_id=tenant["business_id"], branch_id=tenant["branch_id"], number=number,
                  folio=int(number.rsplit("-", 1)[-1]), status="ready", payment_status="paid", channel="delivery",
                  source="pos", subtotal=Decimal("20"), discount=Decimal(discount), delivery_fee=Decimal(delivery),
                  delivery_fee_status="final", total=Decimal(total), version=1)
    db.add(order)
    db.flush()
    db.add_all([OrderItem(order_id=order.id, product_id=tenant["product_id"], product_name="Producto sintético A",
                         quantity=Decimal("1"), unit_price=Decimal("12"), line_total=Decimal("12")),
                OrderItem(order_id=order.id, product_id=tenant["product_id"], product_name="Producto sintético B",
                         quantity=Decimal("2"), unit_price=Decimal("4"), line_total=Decimal("8")),
                Payment(business_id=tenant["business_id"], order_id=order.id, method="cash", status="confirmed",
                        amount=Decimal(total if paid is None else paid))])
    db.flush()
    return order


@pytest.fixture
def sale(tenant, configured):
    with SessionLocal.begin() as db:
        return add_sale(db, tenant).id


def preview_request(sale, **overrides):
    body = {"order_id": sale, "expected_version": 1, "document_type": "03", "customer": {}}
    body.update(overrides)
    return PreviewInput.model_validate(body)


@pytest.mark.parametrize(("total", "requested"), [("700.01", False), ("700.00", True), ("1.00", True)])
def test_identified_boleta_needs_both_number_and_name(total, requested):
    for customer in ({}, {"document_type": "DNI", "document_number": "00000001"}, {"name": "Cliente de prueba"}):
        request = preview_request(1, customer=customer, buyer_identification_requested=requested)
        with pytest.raises(CodedHTTPException) as exc:
            service.customer_for(request, Decimal(total))
        assert exc.value.code == "CUSTOMER_IDENTIFICATION_REQUIRED"
    customer = {"document_type": "DNI", "document_number": "00000001", "name": "Cliente de prueba"}
    request = preview_request(1, customer=customer, buyer_identification_requested=requested)
    assert service.customer_for(request, Decimal(total))["document_number"] == "00000001"


def test_voluntary_identification_keeps_legacy_receipts_and_threshold():
    request = preview_request(1)
    assert service.customer_for(request, Decimal("700.00"))["name"] is None
    intent = DocumentInput.model_validate(request.model_dump() | {"preview_hash": "0" * 64})
    old_body = intent.model_dump(mode="json", exclude={"buyer_identification_requested", "reason_code"})
    assert service.fingerprint(intent) == service.digest(old_body)
    assert service.fingerprint(intent.model_copy(update={"buyer_identification_requested": True})) != service.fingerprint(intent)


def reserve(db, actor, sale, key="fiscal-once", **overrides):
    request = preview_request(sale, **overrides)
    preview = service.prepare_preview(db, actor, request)
    body = DocumentInput.model_validate(request.model_dump() | {"preview_hash": preview["preview_hash"]})
    return service.create_document(db, actor, body, key), body


def contract_configuration(db, actor, *, environment, case="ordinary"):
    changes = {"expected_version": 1, "environment": environment}
    if case in {"exonerated", "unaffected"}:
        affectation = "20" if case == "exonerated" else "30"
        changes.update(default_affectation=affectation, default_tax_rate="0.00",
                       tax_profiles={"delivery": {"affectation": affectation, "tax_rate": "0.00"}})
    elif case in {"mixed", "reduced"}:
        changes.update(default_tax_rate="10.50", reduced_rate_verified=True,
                       tax_profiles={"delivery": {"affectation": "10", "tax_rate": "18.00" if case == "mixed" else "10.50"}})
    service.save_settings(db, actor, settings_body(**changes))


@pytest.mark.parametrize("case", ["exonerated", "unaffected", "mixed", "ruc_no_name"])
def test_development_preflight_blocks_unsupported_contract_before_any_reservation(fiscal_client, actor, sale, case):
    with SessionLocal.begin() as db:
        contract_configuration(db, actor, environment="development", case=case)
    customer = {"document_type": "RUC", "document_number": "20100070970"} if case == "ruc_no_name" else {}
    request = preview_request(sale, customer=customer).model_dump(mode="json")
    preview = fiscal_client.post("/api/v1/fiscal/previews", json=request)
    assert preview.status_code == 422, preview.text
    assert preview.json()["code"] == "PROVIDER_CONTRACT_UNSUPPORTED"
    assert "No se reservó numeración" in preview.json()["detail"]
    # A caller cannot bypass preview admission by supplying an arbitrary hash.
    creation = fiscal_client.post("/api/v1/fiscal/documents", json=request | {"preview_hash": "a" * 64},
                                  headers={"Idempotency-Key": "unsupported-once"})
    assert creation.status_code == 422, creation.text
    assert creation.json()["code"] == "PROVIDER_CONTRACT_UNSUPPORTED"
    with SessionLocal.begin() as db:
        assert not db.scalar(select(FiscalDocument.id))
        assert not db.scalar(select(FiscalConcept.id))
        assert not db.scalar(select(FiscalJob.id))
        assert all(number == 0 for number in db.scalars(select(FiscalSeries.last_number)))
        assert db.get(Order, sale).version == 1
        assert db.scalar(select(func.count(Payment.id))) == 1
        assert not db.scalar(select(KitchenTicket.id))


@pytest.mark.parametrize("case", ["exonerated", "unaffected", "mixed", "ruc_no_name"])
def test_practice_keeps_existing_behavior_for_unverified_real_contracts(actor, sale, case):
    with SessionLocal.begin() as db:
        contract_configuration(db, actor, environment="mock", case=case)
        customer = {"document_type": "RUC", "document_number": "20100070970"} if case == "ruc_no_name" else {}
        document, _ = reserve(db, actor, sale, customer=customer)
        assert document.environment == "mock"
        assert document.number == 1
        assert db.scalar(select(func.count(FiscalDocument.id))) == 1
        assert db.scalar(select(func.count(FiscalJob.id))) == 1


@pytest.mark.parametrize(("kind", "customer", "case"), [
    ("03", {}, "ordinary"),
    ("03", {"document_type": "DNI", "document_number": "00000001"}, "ordinary"),
    ("01", {"document_type": "RUC", "document_number": "20100070970", "name": "Adquirente sintético SAC"}, "ordinary"),
    ("03", {}, "reduced"),
])
def test_development_supported_preflight_is_read_only_then_reserves_once(fiscal_client, actor, sale, kind, customer, case):
    with SessionLocal.begin() as db:
        contract_configuration(db, actor, environment="development", case=case)
    request = preview_request(sale, document_type=kind, customer=customer).model_dump(mode="json")
    preview = fiscal_client.post("/api/v1/fiscal/previews", json=request)
    assert preview.status_code == 200, preview.text
    assert preview.json()["emission_allowed"] is True
    with SessionLocal.begin() as db:
        assert not db.scalar(select(FiscalDocument.id))
        assert not db.scalar(select(FiscalJob.id))
        assert all(number == 0 for number in db.scalars(select(FiscalSeries.last_number)))
    intent = request | {"preview_hash": preview.json()["preview_hash"]}
    created = fiscal_client.post("/api/v1/fiscal/documents", json=intent, headers={"Idempotency-Key": "supported-once"})
    assert created.status_code == 202, created.text
    assert created.json()["number"] == 1
    recovered = fiscal_client.post("/api/v1/fiscal/documents", json=intent, headers={"Idempotency-Key": "supported-once"})
    assert recovered.json()["id"] == created.json()["id"]
    with SessionLocal.begin() as db:
        assert db.scalar(select(func.count(FiscalDocument.id))) == 1
        assert db.scalar(select(func.count(FiscalJob.id))) == 1
        assert db.scalar(select(func.count(Payment.id))) == 1
        assert not db.scalar(select(KitchenTicket.id))


def test_development_receipt_recovers_before_changed_contract_is_checked(actor, sale):
    with SessionLocal.begin() as db:
        contract_configuration(db, actor, environment="development")
        document, intent = reserve(db, actor, sale)
        document_id = document.id
    with SessionLocal.begin() as db:
        issuer = service.issuer_for(db, actor)
        issuer.default_affectation, issuer.default_tax_rate = "20", Decimal("0")
        db.get(Order, sale).status = "cancelled"
    with SessionLocal.begin() as db:
        assert service.create_document(db, actor, intent, "fiscal-once").id == document_id
        assert db.scalar(select(func.count(FiscalDocument.id))) == 1
        assert db.scalar(select(func.count(FiscalJob.id))) == 1


def test_confirm_checks_frozen_issue_date_before_reserving_number(actor, sale, monkeypatch):
    with SessionLocal.begin() as db:
        contract_configuration(db, actor, environment="development")
    old_time = datetime(2026, 11, 7, 4, 59, 59, tzinfo=timezone.utc)
    new_time = datetime(2026, 11, 7, 5, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(service, "utcnow", lambda: old_time)
    with SessionLocal.begin() as db:
        request = preview_request(sale)
        preview = service.prepare_preview(db, actor, request)
        intent = DocumentInput.model_validate(request.model_dump() | {"preview_hash": preview["preview_hash"]})
    clock = iter([old_time, new_time])
    monkeypatch.setattr(service, "utcnow", lambda: next(clock))
    with SessionLocal.begin() as db:
        with pytest.raises(CodedHTTPException) as error:
            service.create_document(db, actor, intent, "midnight-safe")
        assert error.value.code == "PROVIDER_CONTRACT_UNSUPPORTED"
        assert not db.scalar(select(FiscalDocument.id))
        assert not db.scalar(select(FiscalJob.id))
        assert all(number == 0 for number in db.scalars(select(FiscalSeries.last_number)))


def test_preview_decimal_discount_tax_and_no_effects(actor, sale):
    with SessionLocal.begin() as db:
        preview = service.prepare_preview(db, actor, preview_request(sale))
        snapshot = preview["snapshot"]
        assert snapshot["total"] == "23.00"
        assert snapshot["discount"] == "2.00"
        assert [line["discount"] for line in snapshot["items"]] == ["1.20", "0.80", "0.00"]
        assert sum(Decimal(line["net_amount"]) + Decimal(line["tax_amount"]) for line in snapshot["items"]) == Decimal("23")
        assert sum(Decimal(line["total"]) for line in snapshot["items"]) == Decimal("23")
        assert not db.scalar(select(FiscalDocument.id))
        assert not db.scalar(select(FiscalJob.id))
        assert not db.scalar(select(KitchenTicket.id))
        assert db.scalar(select(func.count(Payment.id))) == 1
        assert all(not isinstance(value, float) for line in snapshot["items"] for value in line.values())


def test_idempotency_recovers_before_order_version_or_configuration_checks(actor, sale):
    with SessionLocal.begin() as db:
        document, body = reserve(db, actor, sale)
        document_id = document.id
    with SessionLocal.begin() as db:
        order = db.get(Order, sale)
        order.version += 1
        order.status = "cancelled"
        issuer = service.issuer_for(db, actor)
        issuer.legal_name = "Cambio posterior"
    with SessionLocal.begin() as db:
        recovered = service.create_document(db, actor, body, "fiscal-once")
        assert recovered.id == document_id
        assert db.scalar(select(func.count(FiscalDocument.id))) == 1
        assert db.scalar(select(func.count(FiscalJob.id))) == 1
        assert db.scalar(select(func.count(FiscalConcept.id))) == 3
        assert db.scalar(select(FiscalSeries.last_number).where(FiscalSeries.document_type == "03")) == 1


def test_idempotency_conflict_does_not_change_reserved_document(actor, sale):
    with SessionLocal.begin() as db:
        original, body = reserve(db, actor, sale)
        changed = body.model_copy(update={"customer": body.customer.model_copy(update={"name": "Otra persona"})})
        with pytest.raises(CodedHTTPException, match="otra solicitud") as error:
            service.create_document(db, actor, changed, "fiscal-once")
        assert error.value.code == "IDEMPOTENCY_CONFLICT"
        assert original.snapshot["customer"]["name"] is None


def test_second_primary_document_is_blocked_even_with_another_key(actor, sale):
    with SessionLocal.begin() as db:
        reserve(db, actor, sale)
    with SessionLocal.begin() as db:
        with pytest.raises(CodedHTTPException) as error:
            service.prepare_preview(db, actor, preview_request(sale, document_type="01",
                customer={"document_type": "RUC", "document_number": "20100070970", "name": "Comprador SAC"}))
        assert error.value.code == "SALE_ALREADY_FISCALIZED"


@pytest.mark.parametrize("change,code", [
    ({"version": 2}, "ORDER_VERSION_CONFLICT"),
    ({"status": "draft"}, "ORDER_NOT_ISSUABLE"),
    ({"status": "cancelled"}, "ORDER_NOT_ISSUABLE"),
    ({"delivery_fee_status": "pending"}, "DELIVERY_QUOTE_PENDING"),
    ({"payment_status": "partial"}, "SALE_NOT_FULLY_PAID"),
    ({"total": Decimal("24")}, "SALE_NOT_FULLY_PAID"),
    ({"subtotal": Decimal("30")}, "SALE_TOTAL_INCONSISTENT"),
])
def test_sale_preconditions(actor, sale, change, code):
    with SessionLocal.begin() as db:
        order = db.get(Order, sale)
        for field, value in change.items():
            setattr(order, field, value)
    with SessionLocal.begin() as db:
        with pytest.raises(CodedHTTPException) as error:
            service.prepare_preview(db, actor, preview_request(sale))
        assert error.value.code == code
        assert not db.scalar(select(FiscalDocument.id))


@pytest.mark.parametrize("evidence", [True, False])
def test_pending_review_and_payment_requests_block_fiscal_only(actor, sale, tenant, evidence):
    with SessionLocal.begin() as db:
        if evidence:
            db.add(PaymentEvidence(business_id=tenant["business_id"], order_id=sale, provider="yape",
                                   storage_path="synthetic.jpg", image_sha256="a" * 64, status="under_review"))
        else:
            db.add(OrderPaymentRequest(business_id=tenant["business_id"], branch_id=tenant["branch_id"],
                                      order_id=sale, purpose="delivery", method="yape", amount=Decimal("5"), status="pending"))
    with SessionLocal.begin() as db:
        with pytest.raises(CodedHTTPException) as error:
            service.prepare_preview(db, actor, preview_request(sale))
        assert error.value.code == ("PAYMENT_REVIEW_PENDING" if evidence else "PAYMENT_REQUEST_PENDING")
        assert db.get(Order, sale).status == "ready"
        assert db.scalar(select(func.count(Payment.id))) == 1


def test_invoice_requires_fiscal_customer_but_boleta_name_is_optional(actor, sale):
    with SessionLocal.begin() as db:
        with pytest.raises(CodedHTTPException) as error:
            service.prepare_preview(db, actor, preview_request(sale, document_type="01"))
        assert error.value.code == "INVOICE_CUSTOMER_REQUIRED"
        snapshot = service.prepare_preview(db, actor, preview_request(sale,
            customer={"document_type": "DNI", "document_number": "00123456"}))["snapshot"]
        assert snapshot["customer"]["document_number"] == "00123456"
        assert snapshot["customer"]["name"] is None


def test_verified_regime_not_ruc_prefix_controls_invoice(actor, sale):
    with SessionLocal.begin() as db:
        issuer = service.issuer_for(db, actor)
        issuer.tax_regime = "NRUS"
        with pytest.raises(CodedHTTPException) as error:
            service.prepare_preview(db, actor, preview_request(sale, document_type="01",
                customer={"document_type": "RUC", "document_number": "20100070970", "name": "Comprador SAC"}))
        assert error.value.code == "DOCUMENT_NOT_ALLOWED_FOR_REGIME"
        issuer.tax_profiles = {}
        preview = service.prepare_preview(db, actor, preview_request(sale))
        assert preview["emission_allowed"]
        snapshot = preview["snapshot"]
        assert snapshot["tax_amount"] == snapshot["taxable_base"] == "0.00"
        assert len(snapshot["items"]) == 3  # Two discounted products and delivery.
        for line in snapshot["items"]:
            assert line["affectation"] is None and line["tax_rate"] is None
            assert line["net_amount"] == line["total"] and line["tax_amount"] == "0.00"
        assert sum(Decimal(line["total"]) for line in snapshot["items"]) == Decimal("23.00")
        from app.fiscal.transport import MockApiSunatClient
        pdf = MockApiSunatClient(snapshot).get_pdf("demo", "ticket80mm", "demo")
        assert b"TOTAL PEN 23.00" in pdf and b"Base gravada" not in pdf and b"Impuesto" not in pdf


def test_nrus_saves_dormant_tax_profiles_and_can_return_to_previous_rates(actor, sale):
    with SessionLocal.begin() as db:
        before = service.settings_output(db, actor)["issuer"]
        nrus = service.save_settings(db, actor, settings_body(expected_version=1, tax_regime="NRUS",
            default_affectation="30", default_tax_rate="0", tax_profiles={}))["issuer"]
        assert nrus["tax_regime"] == "NRUS"
        for key in ("default_affectation", "default_tax_rate", "reduced_rate_verified", "tax_profiles"):
            assert nrus[key] == before[key]
        service.save_settings(db, actor, settings_body(expected_version=2, tax_regime="RER"))
        assert Decimal(service.prepare_preview(db, actor, preview_request(sale))["snapshot"]["tax_amount"]) > 0


@pytest.mark.parametrize("kind", ["07", "08"])
def test_nrus_practice_note_keeps_original_unitemised_amounts(actor, sale, kind):
    with SessionLocal.begin() as db:
        service.save_settings(db, actor, settings_body(expected_version=1, tax_regime="NRUS"))
        original, _ = reserve(db, actor, sale)
        original.local_status = "accepted"
        db.flush()
        note, _ = reserve(db, actor, sale, key="nrus-note", document_type=kind, original_document_id=original.id,
                          reason="Ajuste de práctica", adjustment_amount="2.50")
        assert note.snapshot["total"] == "2.50" and note.snapshot["tax_amount"] == "0.00"
        assert note.snapshot["items"][0]["affectation"] is None
        assert db.scalar(select(func.count(Payment.id))) == 1


def test_nrus_development_reserves_one_boleta_at_the_full_product_price(actor, configured, tenant):
    with SessionLocal.begin() as db:
        service.save_settings(db, actor, settings_body(expected_version=1, environment="development", tax_regime="NRUS"))
        sale = add_sale(db, tenant, total="20.00", discount="0", delivery="0").id
        customer = {"document_type": "DNI", "document_number": "00000001"}
        preview = service.prepare_preview(db, actor, preview_request(sale, customer=customer))
        assert preview["allowed_document_types"] == ["03"] and preview["emission_allowed"]
        assert preview["issues"] == []
        assert preview["snapshot"]["total"] == "20.00"
        assert preview["snapshot"]["tax_amount"] == "0.00"
        assert preview["snapshot"]["taxable_base"] == "0.00"
        document, payload = reserve(db, actor, sale, customer=customer)
        assert service.create_document(db, actor, payload, "fiscal-once").id == document.id
        assert document.number == 1 and document.document_type == "03"
        for model in (FiscalDocument, FiscalJob, Payment):
            assert db.scalar(select(func.count(model.id))) == 1
        for kind in ("01", "07", "08"):
            with pytest.raises(CodedHTTPException) as exc:
                service.prepare_preview(db, actor, preview_request(sale, document_type=kind,
                    **({"original_document_id": document.id, "reason": "Prueba", "adjustment_amount": "1.00"}
                       if kind in {"07", "08"} else {})))
            assert exc.value.code == "DOCUMENT_NOT_ALLOWED_FOR_REGIME"


def test_nrus_anonymous_delivery_applies_discount_and_shipping_once(actor, sale):
    with SessionLocal.begin() as db:
        service.save_settings(db, actor, settings_body(expected_version=1, environment="development", tax_regime="NRUS"))
        document, _ = reserve(db, actor, sale)
        from app.fiscal.worker import _body
        body = _body(document)
        lines = body["cac:InvoiceLine"]
        assert [row["cbc:InvoicedQuantity"]["_attributes"]["unitCode"] for row in lines] == ["NIU", "NIU", "ZZ"]
        assert sum(Decimal(row["cbc:LineExtensionAmount"]["_text"]) for row in lines) == Decimal("23.00")
        assert body["cac:LegalMonetaryTotal"]["cbc:PayableAmount"]["_text"] == "23.00"
        assert body["cac:TaxTotal"]["cbc:TaxAmount"]["_text"] == "0.00"
        assert body["cac:AccountingCustomerParty"]["cac:Party"]["cac:PartyIdentification"]["cbc:ID"]["_attributes"] == {"schemeID": "-"}


def test_nrus_development_preview_blocks_unverified_variant_before_reservation(actor, sale):
    with SessionLocal.begin() as db:
        service.save_settings(db, actor, settings_body(expected_version=1, environment="development", tax_regime="NRUS"))
        request = preview_request(sale, customer={"document_type": "RUC", "document_number": "20100070970"})
        before = list(db.scalars(select(FiscalSeries.last_number).order_by(FiscalSeries.id)))
        preview = service.prepare_preview(db, actor, request)
        assert preview["emission_allowed"] is False
        assert preview["issues"][0]["code"] == "NRUS_CONTRACT_UNVERIFIED"
        assert preview["snapshot"]["total"] == "23.00" and preview["snapshot"]["tax_amount"] == "0.00"
        for request_hash in (preview["preview_hash"], "0" * 64):
            with pytest.raises(CodedHTTPException) as error:
                service.create_document(db, actor, DocumentInput.model_validate(
                    request.model_dump() | {"preview_hash": request_hash}), "nrus-demo")
            assert error.value.code == "NRUS_CONTRACT_UNVERIFIED"
        assert list(db.scalars(select(FiscalSeries.last_number).order_by(FiscalSeries.id))) == before
        for model in (FiscalDocument, FiscalConcept, FiscalJob):
            assert db.scalar(select(func.count(model.id))) == 0


def test_delivery_tax_profile_cannot_be_assumed(actor, sale):
    with SessionLocal.begin() as db:
        issuer = service.issuer_for(db, actor)
        issuer.tax_profiles = {}
        with pytest.raises(CodedHTTPException) as error:
            service.prepare_preview(db, actor, preview_request(sale))
        assert error.value.code == "DELIVERY_TAX_PROFILE_REQUIRED"


def test_tax_configuration_is_explicit_and_versioned(actor, tenant, monkeypatch):
    monkeypatch.setattr(service, "utcnow", lambda: datetime(2026, 11, 7, tzinfo=timezone.utc))
    with SessionLocal.begin() as db:
        with pytest.raises(CodedHTTPException) as error:
            service.save_settings(db, actor, settings_body(default_tax_rate="10.5", reduced_rate_verified=False))
        assert error.value.code == "TAX_RATE_NOT_VERIFIED"
        service.save_settings(db, actor, settings_body(default_tax_rate="10.5", reduced_rate_verified=True))
        assert db.scalar(select(func.count(FiscalTaxProfile.id))) == 1
        with pytest.raises(CodedHTTPException) as error:
            service.save_settings(db, actor, settings_body(expected_version=0))
        assert error.value.code == "VERSION_CONFLICT"
        with pytest.raises(CodedHTTPException) as error:
            service.save_settings(db, actor, settings_body(expected_version=1, default_affectation="20", default_tax_rate="18"))
        assert error.value.code == "TAX_CONFIGURATION_INVALID"
        result = service.save_settings(db, actor, settings_body(expected_version=1, default_affectation="20", default_tax_rate="0"))
        assert result["issuer"]["version"] == 2
        assert db.scalar(select(func.count(FiscalTaxProfile.id))) == 2


def test_tenant_and_branch_isolation(actor, sale, tenant):
    outsider = AuthContext("other", "owner", tenant["other_business_id"], tenant["other_branch_id"])
    with SessionLocal.begin() as db:
        document, _ = reserve(db, actor, sale)
        with pytest.raises(CodedHTTPException) as error:
            service.scoped_document(db, outsider, document.id)
        assert error.value.status_code == 404
        with pytest.raises(CodedHTTPException) as error:
            service.prepare_preview(db, outsider, preview_request(sale))
        assert error.value.status_code == 404


@pytest.mark.parametrize("kind", ["07", "08"])
def test_human_note_reserves_no_payments_or_kitchen_changes(actor, sale, kind):
    with SessionLocal.begin() as db:
        original, _ = reserve(db, actor, sale)
        original.local_status, original.provider_status = "accepted", "ACEPTADO"
        original_id = original.id
    with SessionLocal.begin() as db:
        note, _ = reserve(db, actor, sale, key="note-once", document_type=kind,
                          original_document_id=original_id, reason="Ajuste sintético autorizado", adjustment_amount="5.00")
        assert note.primary_order_id is None
        assert note.original_document_id == original_id
        assert note.snapshot["total"] == "5.00"
        assert "reason_code" not in note.snapshot
        assert note.file_name.startswith(f"20100070970-{kind}-B001-")
        assert db.scalar(select(func.count(Payment.id))) == 1
        assert not db.scalar(select(KitchenTicket.id))
        assert db.get(Order, sale).version == 1


@pytest.fixture
def development_original(actor, sale):
    """Only synthetic database state; preparing a document never contacts a provider."""
    with SessionLocal.begin() as db:
        issuer = service.issuer_for(db, actor)
        issuer.environment = "development"
        for row in db.scalars(select(FiscalSeries).where(FiscalSeries.issuer_id == issuer.id)):
            row.environment = "development"
        db.flush()
        original, _ = reserve(db, actor, sale)
        original.local_status, original.provider_status = "accepted", "ACEPTADO"
        return original.id


@pytest.mark.parametrize("kind,code", [("07", None), ("08", None), ("07", "02"), ("08", "01"), ("07", "99"), ("08", "99")])
def test_development_note_requires_explicit_verified_reason_without_effects(actor, sale, development_original, kind, code):
    with SessionLocal.begin() as db:
        request = preview_request(sale, document_type=kind, original_document_id=development_original,
                                  reason="Ajuste sintético autorizado", reason_code=code, adjustment_amount="23.00")
        with pytest.raises(CodedHTTPException) as error:
            service.prepare_preview(db, actor, request)
        assert error.value.code == ("NOTE_REASON_CODE_REQUIRED" if code is None else "NOTE_REASON_CODE_NOT_VERIFIED")
        assert db.scalar(select(func.count(FiscalDocument.id))) == 1
        assert db.scalar(select(func.count(FiscalJob.id))) == 1
        assert db.scalar(select(func.count(Payment.id))) == 1
        assert not db.scalar(select(KitchenTicket.id))


@pytest.mark.parametrize("kind,code,adjustment", [("07", "01", "23.00"), ("08", "02", "5.00")])
def test_verified_note_reason_is_frozen_and_idempotent(actor, sale, development_original, kind, code, adjustment):
    with SessionLocal.begin() as db:
        note, request = reserve(db, actor, sale, key="typed-note-once", document_type=kind,
                                original_document_id=development_original, reason="Ajuste sintético autorizado",
                                reason_code=code, adjustment_amount=adjustment)
        assert note.snapshot["reason_code"] == code
        assert note.snapshot["total"] == adjustment
        note_id = note.id
    with SessionLocal.begin() as db:
        assert service.create_document(db, actor, request, "typed-note-once").id == note_id
        assert db.scalar(select(func.count(FiscalDocument.id))) == 2
        assert db.scalar(select(func.count(FiscalJob.id))) == 2
        assert db.scalar(select(func.count(Payment.id))) == 1
        assert not db.scalar(select(KitchenTicket.id))


def test_development_void_reason_rejects_partial_amount(actor, sale, development_original):
    with SessionLocal.begin() as db:
        with pytest.raises(CodedHTTPException) as error:
            service.prepare_preview(db, actor, preview_request(sale, document_type="07",
                                    original_document_id=development_original, reason="Anulación de prueba",
                                    reason_code="01", adjustment_amount="5.00"))
        assert error.value.code == "NOTE_VOID_REQUIRES_FULL_ORIGINAL"
        assert db.scalar(select(func.count(FiscalDocument.id))) == 1


def test_development_void_preserves_original_concepts_and_financial_values(actor, sale, development_original):
    with SessionLocal.begin() as db:
        original = db.get(FiscalDocument, development_original)
        note, _ = reserve(db, actor, sale, key="full-void-exact", document_type="07",
                          original_document_id=development_original, reason="Anulación de prueba",
                          reason_code="01", adjustment_amount="23.00")
        # The sale includes both a discount and delivery; voiding it must retain
        # their concepts and original per-line rounding rather than collapse them.
        for field in ("items", "subtotal", "discount", "delivery_fee", "total", "taxable_base", "tax_amount"):
            assert note.snapshot[field] == original.snapshot[field]
        assert len(note.snapshot["items"]) > 1
        assert note.snapshot["reason_code"] == "01"
        assert db.get(Order, sale).version == 1
        assert db.scalar(select(func.count(Payment.id))) == 1
        assert not db.scalar(select(KitchenTicket.id))


def test_development_void_reason_rejects_prior_uncertain_credit(actor, sale, development_original):
    with SessionLocal.begin() as db:
        note, _ = reserve(db, actor, sale, key="prior-credit", document_type="07",
                          original_document_id=development_original, reason="Anulación de prueba",
                          reason_code="01", adjustment_amount="23.00")
        note.local_status = "unknown"
    with SessionLocal.begin() as db:
        with pytest.raises(CodedHTTPException) as error:
            service.prepare_preview(db, actor, preview_request(sale, document_type="07",
                                    original_document_id=development_original, reason="Segunda anulación de prueba",
                                    reason_code="01", adjustment_amount="23.00"))
        assert error.value.code == "NOTE_VOID_REQUIRES_FULL_ORIGINAL"
        assert db.scalar(select(func.count(FiscalDocument.id))) == 2


def test_absent_reason_code_preserves_legacy_request_fingerprint(actor, sale):
    with SessionLocal.begin() as db:
        document, body = reserve(db, actor, sale)
        legacy_request = body.model_dump(mode="json", exclude={"reason_code", "buyer_identification_requested"})
        assert service.fingerprint(body) == service.digest(legacy_request)
        document.request_fingerprint = service.digest(legacy_request)
        document_id = document.id
    with SessionLocal.begin() as db:
        recovered = service.create_document(db, actor, DocumentInput.model_validate(legacy_request), "fiscal-once")
        assert recovered.id == document_id


@pytest.mark.parametrize("code", ["1", "001", "ab", "０１"])
def test_note_reason_code_format_is_ascii_two_digits(sale, code):
    with pytest.raises(ValueError):
        preview_request(sale, document_type="07", original_document_id="synthetic-id",
                        reason="Anulación de prueba", reason_code=code, adjustment_amount="23.00")


@pytest.mark.parametrize("kind", ["01", "03"])
def test_primary_document_does_not_accept_note_reason_code(sale, kind):
    with pytest.raises(ValueError):
        preview_request(sale, document_type=kind, reason_code="01")


def test_credit_budget_includes_uncertain_and_pending_notes(actor, sale):
    with SessionLocal.begin() as db:
        original, _ = reserve(db, actor, sale)
        original.local_status = "accepted"
        original_id = original.id
    with SessionLocal.begin() as db:
        note, _ = reserve(db, actor, sale, key="credit-one", document_type="07", original_document_id=original_id,
                          reason="Ajuste sintético autorizado", adjustment_amount="20.00")
        note.local_status = "unknown"
    with SessionLocal.begin() as db:
        with pytest.raises(CodedHTTPException) as error:
            service.prepare_preview(db, actor, preview_request(sale, document_type="07", original_document_id=original_id,
                                    reason="Segundo ajuste sintético", adjustment_amount="4.00"))
        assert error.value.code == "CREDIT_EXCEEDS_ORIGINAL"


def test_changed_configuration_expires_preview_and_freezes_identity_after_issue(actor, sale):
    with SessionLocal.begin() as db:
        preview = service.prepare_preview(db, actor, preview_request(sale))
        body = DocumentInput.model_validate(preview_request(sale).model_dump() | {"preview_hash": preview["preview_hash"]})
    with SessionLocal.begin() as db:
        service.save_settings(db, actor, settings_body(expected_version=1, legal_name="Nuevo nombre confirmado"))
    with SessionLocal.begin() as db:
        with pytest.raises(CodedHTTPException) as error:
            service.create_document(db, actor, body, "outdated-preview")
        assert error.value.code == "PREVIEW_EXPIRED"
        reserve(db, actor, sale)
    with SessionLocal.begin() as db:
        with pytest.raises(CodedHTTPException) as error:
            service.save_settings(db, actor, settings_body(expected_version=2, environment="development"))
        assert error.value.code == "ISSUER_IDENTITY_FROZEN"


def test_reconcile_unknown_never_requeues_a_send(actor, sale):
    with SessionLocal.begin() as db:
        document, _ = reserve(db, actor, sale)
        document.local_status = "unknown"
        service.enqueue_reconcile(db, actor, document)
        service.enqueue_reconcile(db, actor, document)
        job = db.scalar(select(FiscalJob).where(FiscalJob.document_id == document.id))
        assert job.kind == "reconcile"
        assert db.scalar(select(func.count(FiscalEvent.id)).where(FiscalEvent.event == "reconciliation_requested")) == 1


def test_refund_reduces_net_paid_eligibility(actor, sale, tenant):
    with SessionLocal.begin() as db:
        session = CashSession(business_id=tenant["business_id"], branch_id=tenant["branch_id"],
                              register_id=tenant["register_id"], opened_by="synthetic")
        db.add(session)
        db.flush()
        db.add(CashMovement(cash_session_id=session.id, order_id=sale, movement_type="refund",
                            payment_method="cash", amount=Decimal("1")))
    with SessionLocal.begin() as db:
        with pytest.raises(CodedHTTPException) as error:
            service.prepare_preview(db, actor, preview_request(sale))
        assert error.value.code == "SALE_NOT_FULLY_PAID"


@pytest.fixture
def fiscal_client(actor, monkeypatch, tmp_path):
    monkeypatch.setenv("FISCAL_LOCAL_ENABLED", "true")
    monkeypatch.setenv("FISCAL_LOCAL_ROOT", str(tmp_path / "private"))
    monkeypatch.setenv("FISCAL_KEY_FILE", str(tmp_path / "separate.key"))
    application = FastAPI()
    application.include_router(router)
    application.dependency_overrides[fiscal_user] = lambda: actor
    application.dependency_overrides[fiscal_human] = lambda: actor

    @application.exception_handler(CodedHTTPException)
    async def handled(request, exc):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail, "code": exc.code})

    with TestClient(application, base_url="http://127.0.0.1") as client:
        yield client


def test_api_preview_create_and_recovery(fiscal_client, actor, sale):
    request = preview_request(sale).model_dump(mode="json")
    response = fiscal_client.post("/api/v1/fiscal/previews", json=request)
    assert response.status_code == 200, response.text
    body = request | {"preview_hash": response.json()["preview_hash"]}
    created = fiscal_client.post("/api/v1/fiscal/documents", json=body, headers={"Idempotency-Key": "api-once"})
    assert created.status_code == 202, created.text
    repeated = fiscal_client.post("/api/v1/fiscal/documents", json=body, headers={"Idempotency-Key": "api-once"})
    assert repeated.json()["id"] == created.json()["id"]
    assert fiscal_client.get("/api/v1/fiscal/documents").json()["items"][0]["id"] == created.json()["id"]
    assert "personaToken" not in created.text
    assert fiscal_client.get("/api/v1/fiscal/settings").json()["production_enabled"] is False


def test_new_pos_sale_from_empty_cash_register_to_boleta(client, auth_headers, tenant, configured, fiscal_client):
    from app.models import CashRegister, Product

    # The local development restaurant starts with an uncategorized pizza and no shift.
    with SessionLocal.begin() as db:
        db.get(Product, tenant["product_id"]).category_id = None
        db.delete(db.get(CashRegister, tenant["register_id"]))

    branch_id = tenant["branch_id"]
    catalog = client.get(f"/api/v1/catalog?branch_id={branch_id}", headers=auth_headers)
    assert catalog.status_code == 200, catalog.text
    pizza = next(item for item in catalog.json()["products"] if item["id"] == tenant["product_id"])
    assert pizza["category_id"] is None and pizza["available"]
    for resource in ("registers", "sessions"):
        response = client.get(f"/api/v1/cash/{resource}?branch_id={branch_id}", headers=auth_headers)
        assert response.status_code == 200 and response.json() == [], response.text

    order = client.post("/api/v1/orders", headers=auth_headers | {"Idempotency-Key": "drawer-order"},
                        json={"branch_id": branch_id, "channel": "takeaway",
                              "items": [{"product_id": pizza["id"], "quantity": 1}]})
    assert order.status_code == 201, order.text
    draft = order.json()
    order_path = f"/api/v1/orders/{draft['id']}"
    request = {"order_id": draft["id"], "document_type": "03", "customer": {}}
    premature = fiscal_client.post("/api/v1/fiscal/previews", json=request | {"expected_version": draft["version"]})
    assert premature.json()["code"] == "ORDER_NOT_ISSUABLE", premature.text

    cash_headers = auth_headers | {"Idempotency-Key": "drawer-cash"}
    cash_body = {"method": "cash", "amount": draft["total"], "cash_session_id": None, "expected_version": draft["version"]}
    paid = client.post(f"{order_path}/payments", headers=cash_headers, json=cash_body)
    assert paid.status_code == 201, paid.text
    assert paid.json()["payment"]["cash_session_id"]
    assert client.post(f"{order_path}/payments", headers=cash_headers, json=cash_body).json()["payment"] == paid.json()["payment"]
    confirmed = client.post(f"{order_path}/confirm-and-send", headers=auth_headers | {"Idempotency-Key": "drawer-confirm"},
                            json={"expected_version": paid.json()["order"]["version"]})
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["order"]["payment_status"] == "paid"
    assert len(confirmed.json()["tickets"]) == 1

    request["expected_version"] = confirmed.json()["order"]["version"]
    preview = fiscal_client.post("/api/v1/fiscal/previews", json=request)
    assert preview.status_code == 200, preview.text
    intent = request | {"preview_hash": preview.json()["preview_hash"]}
    issue_headers = {"Idempotency-Key": "drawer-boleta"}
    receipt = fiscal_client.post("/api/v1/fiscal/documents", json=intent, headers=issue_headers)
    assert receipt.status_code == 202 and receipt.json()["environment"] == "mock", receipt.text
    assert fiscal_client.post("/api/v1/fiscal/documents", json=intent, headers=issue_headers).json()["id"] == receipt.json()["id"]
    with SessionLocal.begin() as db:
        for model in (CashRegister, CashSession, Payment, KitchenTicket, FiscalDocument, FiscalJob):
            assert db.scalar(select(func.count(model.id))) == 1, model.__name__


def test_api_rejects_unknown_fields_and_preserves_document_zeros(fiscal_client, sale):
    body = preview_request(sale).model_dump(mode="json") | {"personaToken": "must-not-be-accepted"}
    assert fiscal_client.post("/api/v1/fiscal/previews", json=body).status_code == 422
    with pytest.raises(ValueError):
        PreviewInput.model_validate(body)
    for invalid in ({"document_type": "DNI", "document_number": "123"},
                    {"document_type": "RUC", "document_number": "12345678"}):
        with pytest.raises(ValueError):
            preview_request(sale, customer=invalid)


def test_api_reconcile_stable_receipt_after_status_changes(fiscal_client, actor, sale):
    with SessionLocal.begin() as db:
        document, _ = reserve(db, actor, sale)
        document.local_status = "unknown"
        document_id = document.id
    path = f"/api/v1/fiscal/documents/{document_id}/reconcile"
    initial = fiscal_client.post(path, headers={"Idempotency-Key": "recovery-once"})
    assert initial.status_code == 202, initial.text
    with SessionLocal.begin() as db:
        document = db.get(FiscalDocument, document_id)
        document.local_status = "accepted"
        job = db.scalar(select(FiscalJob).where(FiscalJob.document_id == document_id))
        job.status = "done"
    repeated = fiscal_client.post(path, headers={"Idempotency-Key": "recovery-once"})
    assert repeated.json() == initial.json()
    with SessionLocal.begin() as db:
        assert db.scalar(select(FiscalJob.status).where(FiscalJob.document_id == document_id)) == "done"


def test_artifact_and_local_mail_recover_without_duplicate_audit(fiscal_client, actor, sale, tmp_path, monkeypatch):
    from app.fiscal.artifacts import ArtifactStore
    from app.fiscal.config import FiscalSettings
    configuration = FiscalSettings.from_env()
    with SessionLocal.begin() as db:
        document, _ = reserve(db, actor, sale)
        document.local_status = "accepted"
        document_id = document.id
        values = ArtifactStore(configuration.root).put(actor.business_id, actor.branch_id, document_id,
                         "pdf", b"%PDF-synthetic-without-fiscal-value", "A4")
        artifact = FiscalArtifact(document_id=document_id, kind="pdf", format="A4", media_type="application/pdf", **values)
        db.add(artifact)
        db.flush()
        artifact_id = artifact.id
    response = fiscal_client.get(f"/api/v1/fiscal/documents/{document_id}/artifacts/{artifact_id}")
    assert response.status_code == 200
    assert response.content == b"%PDF-synthetic-without-fiscal-value"
    path = f"/api/v1/fiscal/documents/{document_id}/email"
    headers = {"Idempotency-Key": "mail-once"}
    result = fiscal_client.post(path, json={"email": "prueba@example.invalid"}, headers=headers)
    assert result.status_code == 202, result.text
    assert result.json()["delivery_confirmed"] is False
    assert fiscal_client.post(path, json={"email": "prueba@example.invalid"}, headers=headers).json() == result.json()
    assert fiscal_client.post(path, json={"email": "otra@example.invalid"}, headers=headers).status_code == 409
    with SessionLocal.begin() as db:
        assert db.scalar(select(func.count(FiscalEvent.id)).where(FiscalEvent.event == "local_mail_spooled")) == 1
    assert len(list((configuration.root / "mail-spool").rglob("*.eml"))) == 1


def test_human_permission_denies_developer_identity(actor, tenant, monkeypatch):
    from starlette.requests import Request
    monkeypatch.setenv("FISCAL_LOCAL_ENABLED", "true")
    request = Request({"type": "http", "method": "GET", "path": "/api/v1/fiscal/settings",
                       "headers": [], "client": ("127.0.0.1", 1234), "server": ("127.0.0.1", 8017), "scheme": "http"})
    with SessionLocal.begin() as db:
        with pytest.raises(CodedHTTPException) as error:
            fiscal_user(request, AuthContext("dev", "owner", tenant["business_id"], tenant["branch_id"]), db)
        assert error.value.code == "FISCAL_HUMAN_PERMISSION_REQUIRED"
        assert fiscal_user(request, actor, db) == actor
        request.scope["client"] = ("10.0.0.50", 1234)
        with pytest.raises(CodedHTTPException) as error:
            fiscal_user(request, actor, db)
        assert error.value.code == "FISCAL_LOOPBACK_ONLY"


def test_module_disabled_by_default(monkeypatch):
    from app.fiscal.config import FiscalSettings
    monkeypatch.delenv("FISCAL_LOCAL_ENABLED", raising=False)
    assert FiscalSettings.from_env().enabled is False


def test_rounding_allocates_exact_cents():
    assert sum(service.allocations(Decimal("0.02"), [Decimal("0.01")] * 3)) == Decimal("0.02")
    with pytest.raises(CodedHTTPException):
        service.money(1.1)
