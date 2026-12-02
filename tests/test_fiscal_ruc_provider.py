from dataclasses import replace
import logging

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from app.auth import get_current_user
from app.database import get_db
from app.fiscal import identity
from app.fiscal.api import router
from app.fiscal.config import PILOT_RUC
from app.fiscal.models import FiscalDocument, FiscalSeries
from app.models import Order
from test_fiscal_dni_provider import lookup


@pytest.fixture
def ruc(lookup, monkeypatch, tmp_path):
    lookup.kind, lookup.number, lookup.token = "RUC", "20111111111", "PRD_mock_for_ruc_test_only"
    lookup.settings = replace(lookup.settings, production_scope=(lookup.user.business_id, lookup.user.branch_id),
                              development_network_allowed=False, production_issuance_enabled=False)
    lookup.issuer.environment = "production"
    lookup.issuer.ruc = PILOT_RUC
    lookup.issuer.provider_persona_id = "persona_synthetic"
    series = lookup.db.scalar(select(FiscalSeries).where(FiscalSeries.issuer_id == lookup.issuer.id))
    series.environment = "production"
    series.ruc = PILOT_RUC
    lookup.db.flush()
    lookup.verification["production"] = True
    monkeypatch.setenv("FISCAL_PILOT_PERSONA_ID", "persona_synthetic")
    monkeypatch.setenv("FISCAL_PILOT_PERSONA_TOKEN", lookup.token)
    monkeypatch.setenv("FISCAL_PADRON_INDEX", str(tmp_path / "absent.db"))
    lookup.payload = {"success": True, "data": {"nombre": "Café  del Sur S.A.C.", "ruc": lookup.number,
                                                "domicilio": {"direccion": "Dato innecesario"}}}
    return lookup


def test_authorized_cashier_can_lookup_in_own_order_with_issuance_paused(ruc, tenant, caplog):
    caplog.set_level(logging.DEBUG)
    app = FastAPI()
    app.include_router(router)
    user = replace(ruc.user, role="cashier", staff_member_id=2, device_id=970)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: ruc.db
    foreign = Order(business_id=tenant["other_business_id"], branch_id=tenant["other_branch_id"],
                    channel="takeaway", number="FOREIGN")
    ruc.db.add(foreign)
    ruc.db.flush()
    endpoint = "/api/v1/fiscal/identity-lookup"
    body = {"usage": "buyer", "document_type": "RUC", "document_number": ruc.number}
    with TestClient(app) as client:
        assert client.post(endpoint, json={**body, "order_id": foreign.id}).status_code == 404
        assert client.post(endpoint, json={**body, "usage": "issuer"}).status_code == 403
        assert not ruc.requests and not ruc.checked
        response = client.post(endpoint, json={**body, "order_id": ruc.order.id})
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == {"source": "apisunat", "status": "found", "name": "Café del Sur S.A.C.",
                                   "source_date": None}
        assert len(ruc.checked) == len(ruc.requests) == 1
        assert ruc.db.scalar(select(FiscalDocument.id)) is None
    for private in (ruc.number, ruc.token, "Café", "Dato innecesario", "/getRUC"):
        assert private not in caplog.text


def test_verified_owner_can_lookup_only_the_enrolled_issuer_with_its_saved_token(ruc, monkeypatch):
    from cryptography.fernet import Fernet
    from app.fiscal.security import pilot_link_cipher
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: replace(ruc.user, role="owner", verified_account_session=True)
    app.dependency_overrides[get_db] = lambda: ruc.db
    monkeypatch.setenv("FISCAL_PILOT_LINK_KEY", Fernet.generate_key().decode())
    monkeypatch.delenv("FISCAL_PILOT_PERSONA_TOKEN")
    ruc.issuer.provider_token_ciphertext = pilot_link_cipher(ruc.issuer).encrypt(ruc.token.encode())
    ruc.number = PILOT_RUC
    ruc.payload["data"]["ruc"] = PILOT_RUC
    with TestClient(app) as client:
        body = {"usage": "issuer", "document_type": "RUC", "document_number": "20111111111"}
        assert client.post("/api/v1/fiscal/identity-lookup", json=body).status_code == 422
        assert not ruc.checked and not ruc.requests
        body["document_number"] = PILOT_RUC
        result = client.post("/api/v1/fiscal/identity-lookup", json=body)
        assert result.status_code == 200 and result.json()["source"] == "apisunat"
        assert result.json()["name"] == "Café del Sur S.A.C."
        assert len(ruc.requests) == 1


@pytest.mark.parametrize("state", ["found", "ambiguous", "not_found", "unavailable"])
def test_resolve_locally_before_calling_provider(ruc, state, monkeypatch):
    local = {"source": "sunat_padron", "source_date": "2026-11-28", "status": state,
             "name": "Empresa local" if state == "found" else None}
    monkeypatch.setattr(identity, "lookup_ruc", lambda _: local)
    result = identity.lookup_buyer_ruc(ruc.db, ruc.user, ruc.number)
    if state in ("found", "ambiguous"):
        assert result == local and not ruc.checked and not ruc.requests
    else:
        assert result["name"] == "Café del Sur S.A.C." and len(ruc.requests) == 1


@pytest.mark.parametrize("failure", ["bad_name", "wrong_ruc", "negative", "timeout", "403", "wrong_company"])
def test_invalid_or_failed_ruc_lookup_leaves_manual_entry_available(ruc, failure, caplog):
    if failure == "bad_name":
        ruc.payload["data"]["nombre"] = {"nombre": "unexpected"}
    elif failure == "wrong_ruc":
        ruc.payload["data"]["ruc"] = "20999999999"
    elif failure == "negative":
        ruc.payload["success"] = False
    elif failure == "timeout":
        ruc.raw = TimeoutError("private details")
    elif failure == "403":
        ruc.lookup_status = 403
    elif failure == "wrong_company":
        ruc.verification["personaId"] = "wrong-issuer"
    result = identity.lookup_buyer_ruc(ruc.db, ruc.user, ruc.number)
    assert result == {"source": "apisunat", "status": "unavailable", "name": None, "source_date": None}
    assert len(ruc.requests) == int(failure != "wrong_company")
    assert ruc.token not in caplog.text and ruc.number not in caplog.text and "/getRUC" not in caplog.text


def test_ruc_fallback_is_scoped_to_the_production_issuer(lookup, tmp_path, monkeypatch):
    monkeypatch.setenv("FISCAL_PADRON_INDEX", str(tmp_path / "absent.db"))
    for scope in (None, (90, 91), (lookup.user.business_id, lookup.user.branch_id)):
        lookup.settings = replace(lookup.settings, production_scope=scope)
        result = identity.lookup_buyer_ruc(lookup.db, lookup.user, "20111111111")
        assert result["source"] == "sunat_padron" and result["status"] == "unavailable"
    assert not lookup.checked and not lookup.requests
