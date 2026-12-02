"""Only synthetic identities and intercepted transports are used here."""
from dataclasses import replace
from io import BytesIO
import json
import logging
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth import AuthContext, get_current_user
from app.database import SessionLocal, get_db
from app.fiscal import dni_provider
from app.fiscal.api import router
from app.fiscal.config import FiscalSettings
from app.fiscal.identity import lookup_dni
from app.fiscal.models import FiscalDocument, FiscalIssuer, FiscalSeries
from app.fiscal.security import CredentialVault, ProviderCredentials
from app.models import Order, utcnow


@pytest.fixture
def lookup(tenant, monkeypatch, tmp_path):
    settings = FiscalSettings(enabled=True, development_network_allowed=True, root=tmp_path / "vault",
                              key_file=tmp_path / "private.key")
    user = AuthContext("fixture", "owner", tenant["business_id"], tenant["branch_id"])
    credentials = ProviderCredentials("persona_synthetic", "DEV_local_synthetic_private_token")
    vault = CredentialVault(settings.root, settings.key_file)
    vault.save(user.business_id, user.branch_id, credentials)
    state = SimpleNamespace(settings=settings, user=user, vault=vault, token=credentials.persona_token,
        kind="DNI", number="00000123", check_status=200, checked=[], requests=[], debug=None, lookup_status=200,
        payload={"success": True, "data": {"nombre": "Ana María", "apellido_paterno": "Núñez",
                 "apellido_materno": "Díaz", "domicilio": {"direccion": "Dato descartado"}}},
        verification={"production": False, "personaId": credentials.persona_id, "type": "03", "serie": "B001",
                      "lastNumber": None, "suggestedNumber": "00000001"}, raw=None)
    monkeypatch.setattr(FiscalSettings, "from_env", classmethod(lambda cls: state.settings))

    def check(request):
        assert str(request.url) == "https://back.apisunat.com/personas/lastDocument"
        assert request.method == "POST"
        body = json.loads(request.content)
        assert body["personaId"] == credentials.persona_id and body["personaToken"] == state.token
        assert body["type"] == "03" and body["serie"] == "B001"
        assert state.number not in str(body)
        state.checked.append(True)
        return httpx.Response(state.check_status, json=state.verification)

    monkeypatch.setattr(dni_provider, "Client", lambda **opts: httpx.Client(transport=httpx.MockTransport(check), **opts))

    class Server:
        def __init__(self, host, timeout):
            assert host == "back.apisunat.com" and 0 < timeout <= 5

        def set_debuglevel(self, level):
            state.debug = level

        def request(self, method, path, headers):
            assert state.debug == 0
            assert method == "GET" and headers["Cache-Control"] == "no-store"
            parsed = urlsplit(path)
            assert parsed.path == f"/personas/persona_synthetic/get{state.kind}"
            assert parse_qs(parsed.query) == {state.kind.lower(): [state.number], "personaToken": [state.token]}
            state.requests.append(True)

        def getresponse(self):
            if isinstance(state.raw, Exception):
                raise state.raw
            payload = json.dumps(state.payload).encode() if state.raw is None else state.raw
            return SimpleNamespace(status=state.lookup_status, read=BytesIO(payload).read)

        def close(self):
            pass

    monkeypatch.setattr(dni_provider, "HTTPSConnection", Server)
    with SessionLocal.begin() as db:
        issuer = FiscalIssuer(business_id=user.business_id, branch_id=user.branch_id, environment="development",
            ruc="20100070970", legal_name="Sintético", address="Calle 1", ubigeo="150101",
            tax_regime="RMT", verification_note="Perfil sintético", verified_at=utcnow())
        order = Order(business_id=user.business_id, branch_id=user.branch_id, channel="takeaway", number="SYN-1")
        db.add_all([issuer, order])
        db.flush()
        series = FiscalSeries(issuer_id=issuer.id, environment="development", ruc=issuer.ruc,
                              document_type="03", series="B001", last_number=0, enabled=True)
        db.add(series)
        db.flush()
        state.issuer = issuer
        state.order = order
        state.db = db
        yield state


def test_new_dni_returns_only_the_public_widget_name(lookup, caplog):
    caplog.set_level(logging.DEBUG)
    result = lookup_dni(lookup.db, lookup.user, lookup.number)
    assert result == {"source": "apisunat", "status": "found", "source_date": None, "name": "Ana María Núñez Díaz"}
    assert len(lookup.checked) == len(lookup.requests) == 1
    assert lookup.number not in caplog.text and lookup.token not in caplog.text
    assert lookup.db.query(FiscalDocument).count() == 0


def test_checkout_route_filters_foreign_orders_before_external_lookup(lookup, tenant):
    app = FastAPI()
    app.include_router(router)
    user = replace(lookup.user, staff_member_id=2, device_id=970)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: lookup.db
    foreign = Order(business_id=tenant["other_business_id"], branch_id=tenant["other_branch_id"],
                    channel="takeaway", number="SYN-OUTSIDE")
    lookup.db.add(foreign)
    lookup.db.flush()
    payload = {"usage": "buyer", "document_type": "DNI", "document_number": lookup.number}
    with TestClient(app, client=("127.0.0.1", 60020)) as client:
        endpoint = "/api/v1/fiscal/identity-lookup"
        assert client.post(endpoint, json={**payload, "order_id": foreign.id}).status_code == 404
        assert not lookup.checked and not lookup.requests
        response = client.post(endpoint, json={**payload, "order_id": lookup.order.id})
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == {"status": "found", "source": "apisunat", "name": "Ana María Núñez Díaz",
                                   "source_date": None}
        assert len(lookup.requests) == 1


@pytest.mark.parametrize("failure", ["redirect", "not_found_http", "auth", "rate", "timeout", "struct", "negative",
                                      "empty", "invalid", "oversize", "error", "control", "secret"])
def test_provider_failures_are_unavailable_without_retry_or_personal_details(lookup, failure, caplog):
    caplog.set_level(logging.WARNING)
    if failure in {"redirect", "not_found_http", "auth", "rate"}:
        lookup.lookup_status = {"redirect": 307, "not_found_http": 404, "auth": 403, "rate": 429}[failure]
    elif failure == "timeout":
        lookup.raw = TimeoutError("private transport details")
    elif failure == "negative":
        lookup.payload["success"] = False
    elif failure == "empty":
        lookup.payload["data"] = {}
    elif failure == "error":
        lookup.payload["error"] = "unavailable"
    elif failure == "struct":
        lookup.payload["data"] = {"nombre": ["unexpected"]}
    elif failure == "control":
        lookup.payload["data"]["nombre"] = "Ana\x00"
    elif failure == "secret":
        lookup.payload["data"]["nombre"] = lookup.token
    else:
        lookup.raw = b"{" if failure == "invalid" else b" " * 65537
    assert lookup_dni(lookup.db, lookup.user, lookup.number) == {
        "status": "unavailable", "name": None, "source": "apisunat", "source_date": None}
    assert len(lookup.requests) == 1
    codes = {"redirect": "HTTP_307", "not_found_http": "HTTP_404", "auth": "HTTP_403", "rate": "HTTP_429",
             "timeout": "LOOKUP_TRANSPORT_FAILURE", "negative": "NEGATIVE_RESPONSE", "error": "PROVIDER_ERROR",
             "invalid": "LOOKUP_FAILURE", "oversize": "OVERSIZE"}
    assert caplog.messages == ["APISUNAT_DNI_" + codes.get(failure, "INVALID_NAME")]


@pytest.mark.parametrize("guard", ["practice", "offline", "credentials", "prod_token", "provider_production", "wrong_persona", "denied"])
def test_no_dni_leaves_until_authorized_for_the_development_company(lookup, guard):
    if guard == "practice":
        lookup.issuer.environment = "mock"
    elif guard == "offline":
        lookup.settings = replace(lookup.settings, development_network_allowed=False)
    elif guard == "credentials":
        lookup.settings = replace(lookup.settings, key_file=lookup.settings.key_file.with_name("absent.key"))
    elif guard == "prod_token":
        with pytest.raises(ValueError, match="FISCAL_DEVELOPMENT_VAULT_ONLY"):
            lookup.vault.save(lookup.user.business_id, lookup.user.branch_id,
                              ProviderCredentials("persona_synthetic", "PRD_local_synthetic_private_token", "production"))
        assert not lookup.requests
        return
    elif guard == "provider_production":
        lookup.verification["production"] = True
    elif guard == "wrong_persona":
        lookup.verification["personaId"] = "another_persona"
    else:
        lookup.check_status = 403
    result = lookup_dni(lookup.db, lookup.user, lookup.number)
    assert result["name"] is None
    assert not lookup.requests
    assert len(lookup.checked) == int(guard in {"provider_production", "wrong_persona", "denied"})


def test_existing_and_ambiguous_dni_do_not_contact_provider(lookup):
    for serial, name in enumerate(("Ana Uno", "Ana Dos"), 1):
        lookup.db.add(FiscalDocument(business_id=lookup.user.business_id, branch_id=lookup.user.branch_id,
            issuer_id=lookup.issuer.id, order_id=lookup.order.id, environment=lookup.issuer.environment,
            ruc=lookup.issuer.ruc, document_type="03", series="B001", number=serial, file_name=f"synthetic-{serial}",
            local_status="accepted", provider_status="ACEPTADO", preview_hash="fake", request_fingerprint="fake",
            idempotency_key=f"fake-{serial}", created_by="synthetic",
            snapshot={"customer": {"document_type": "DNI", "document_number": lookup.number, "name": name}}))
        lookup.db.flush()
        result = lookup_dni(lookup.db, lookup.user, lookup.number)
        assert result["status"] == ("found" if serial == 1 else "ambiguous")
        assert not lookup.checked and not lookup.requests
