"""Onboarding a commercial branch must not consume numbers or expose another branch."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from importlib import import_module
import sqlite3
from threading import Barrier

from alembic.migration import MigrationContext
from alembic.operations import Operations
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.pool import NullPool

from app.api import restaurant_context
from app.auth import get_current_user
from app.database import SessionLocal, engine
from app.errors import CodedHTTPException
from app.fiscal import padron
from app.fiscal import service
from app.fiscal.api import router
from app.fiscal.config import FiscalSettings
from app.fiscal.models import FiscalDocument, FiscalIssuer, FiscalSeries
from app.fiscal.owner_link import LinkInput, save_link
from app.fiscal.security import issuer_credentials
from app.fiscal.transport import ApiSunatClient
from app.models import Branch, Category, Membership, Product
from test_fiscal_core import actor, add_sale, reserve, settings_body


PREFIX = "/api/v1/fiscal"


def test_link_migrations_preserve_existing_issuer():
    temporary = create_engine(engine.url, poolclass=NullPool)
    with temporary.begin() as db:
        db.execute(text("CREATE TEMPORARY TABLE fiscal_issuers (id INTEGER PRIMARY KEY, provider_persona_id VARCHAR(100))"))
        db.execute(text("INSERT INTO fiscal_issuers VALUES (1, 'previous-company')"))
        with Operations.context(MigrationContext.configure(db)):
            import_module("migrations.versions.20261129_0034_fiscal_owner_link").upgrade()
            import_module("migrations.versions.20261202_0035_fiscal_commercial_links").upgrade()
        assert db.execute(text("SELECT provider_persona_id, provider_token_ciphertext, provider_link_checked_at, "
                               "development_persona_id, development_token_ciphertext, development_checked_at "
                               "FROM fiscal_issuers")).one() == ("previous-company", None, None, None, None, None)


@pytest.fixture
def setup_pos(actor, monkeypatch):
    owner = replace(actor, device_id=None, staff_member_id=None, verified_account_session=True)
    session = {"user": owner}
    settings = FiscalSettings(enabled=True, commercial=True, production_issuance_enabled=True)
    monkeypatch.setenv("FISCAL_COMMERCIAL_ENABLED", "true")
    monkeypatch.setenv("FISCAL_COMMERCIAL_LINK_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(FiscalSettings, "from_env", staticmethod(lambda: settings))
    numbers = {}
    calls = []

    def reply(provider, method, path, *, json):
        assert (method, path) == ("POST", "/personas/lastDocument")
        kind, series = json["type"], json["serie"]
        calls.append((provider.credentials.environment, kind, series))
        last = numbers.get(series, 0)
        return {"production": provider.credentials.environment == "production", "type": kind,
                "serie": series, "personaId": json["personaId"],
                "lastNumber": f"{last:08d}" if last else None, "suggestedNumber": f"{last + 1:08d}"}

    monkeypatch.setattr(ApiSunatClient, "_json", reply)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: session["user"]

    @app.exception_handler(CodedHTTPException)
    async def error(request, exc):
        return JSONResponse({"detail": exc.detail, "code": exc.code}, status_code=exc.status_code)

    with TestClient(app) as client:
        yield client, session, owner, numbers, calls


def profile(**changes):
    return settings_body(environment="production", series=[], **changes).model_dump(mode="json")


def link(env="production", **changes):
    return {"environment": env, "persona_id": "persona-synthetic", "persona_token": (
        "PRD_test-only-12345678" if env == "production" else "DEV_test-only-12345678"),
        "confirmed_ruc": "20100070970", "identity_confirmed": True,
        "boleta_series": "B021", "factura_series": "F021", **changes}


def save_profile(client, **changes):
    result = client.put(PREFIX + "/settings", json=profile(**changes))
    assert result.status_code == 200, result.text


@pytest.mark.parametrize("regime", ["RMT", "NRUS"])
def test_owner_shares_only_the_business_connection_and_rotations(setup_pos, tenant, regime):
    client, session, owner, numbers, calls = setup_pos
    save_profile(client, tax_regime=regime)
    invoice = None if regime == "NRUS" else "F021"
    assert client.put(PREFIX + "/link", json=link(factura_series=invoice)).status_code == 200
    with SessionLocal.begin() as db:
        source = db.scalar(select(FiscalIssuer))
        sibling = Branch(business_id=owner.business_id, name="La Tiendita", slug="tiendita")
        db.add(sibling)
        db.flush()
        first_id, sibling_id, ruc = source.id, sibling.id, source.ruc
        db.add(Membership(auth_user_id=owner.user_id, role="owner", business_id=owner.business_id))

    local = replace(owner, branch_id=sibling_id)
    session["user"] = local
    choices = client.get(PREFIX + "/settings").json()["business_connections"]
    assert [(c["issuer_id"], c["ruc"]) for c in choices] == [(first_id, ruc)]
    assert not client.get(PREFIX + "/sales-profile").json()["production_enabled"]
    form = {"source_issuer_id": first_id, "source_version": choices[0]["version"], "expected_version": 0,
            "confirmed_ruc": ruc, "identity_confirmed": True, "establishment_code": "0014",
            "boleta_series": "B022", "factura_series": "F022" if invoice else None}
    shared = PREFIX + "/link/shared"
    if not invoice:
        assert client.put(shared, json={**form, "factura_series": "F022"}).json()["code"] == "FISCAL_LINK_REGIME"
    assert client.put(shared, json={**form, "boleta_series": "B021"}).json()["code"] == "FISCAL_LINK_SERIES_CONFLICT"
    numbers["B022"] = 12
    result = client.put(shared, json=form)
    assert result.status_code == 200, result.text
    assert result.json()["shared_issuer_id"] == first_id and result.json()["establishment_code"] == "0014"
    assert result.json()["issuance_enabled"]
    assert {r["series"] for r in client.get(PREFIX + "/sales-profile").json()["issuer"]["series"]} == (
        {"B022", "F022"} if invoice else {"B022"})
    assert client.put(shared, json=form).status_code == 409
    settings = client.get(PREFIX + "/settings").json()["issuer"]
    assert [r["last_number"] for r in settings["series"] if r["series"] == "B022"] == [12]
    session["user"] = owner
    refreshed = "PRD_test-only-renewed-12345"
    assert client.put(PREFIX + "/link", json=link(persona_token=refreshed, factura_series=invoice)).status_code == 200
    with SessionLocal.begin() as db:
        branch = db.scalar(select(FiscalIssuer).where(FiscalIssuer.branch_id == sibling_id))
        assert branch.provider_token_ciphertext is None
        assert issuer_credentials(branch).persona_token == refreshed
        assert db.get(FiscalIssuer, first_id).establishment_code == "0000"
    if invoice:
        save_profile(client, expected_version=1, tax_regime="NRUS")
        session["user"] = local
        assert not client.get(PREFIX + "/sales-profile").json()["production_enabled"]
        assert client.get(PREFIX + "/settings").json()["business_regime_changed"]
        changed = client.get(PREFIX + "/link").json()
        assert client.put(shared, json={**form, "expected_version": changed["version"],
            "source_version": changed["business_connections"][0]["version"], "factura_series": None}).status_code == 200
        assert client.get(PREFIX + "/sales-profile").json()["issuer"]["tax_regime"] == "NRUS"
    session["user"] = replace(local, branch_id=tenant["other_branch_id"], business_id=tenant["other_business_id"])
    assert not client.get(PREFIX + "/settings").json()["business_connections"]
    assert client.put(shared, json=form).status_code == 409
    session["user"] = replace(local, branch_ids=(sibling_id,))
    assert not client.get(PREFIX + "/link").json()["business_connections"]
    assert client.put(shared, json={**form, "expected_version": settings["version"]}).status_code == 409
    with SessionLocal.begin() as db:
        original_invite = db.scalar(select(Membership).where(Membership.auth_user_id == owner.user_id))
        original_invite.branch_id = sibling_id
        original_invite.role = "cashier"
    session["user"] = replace(local, staff_member_id=15, branch_ids=(owner.branch_id, sibling_id))
    assert [c["issuer_id"] for c in client.get(PREFIX + "/link").json()["business_connections"]] == [first_id]


@pytest.mark.parametrize("kind, prefix", [("01", "F"), ("03", "B")])
def test_shared_connection_parallel_sales_have_distinct_series(setup_pos, tenant, kind, prefix):
    if engine.dialect.name != "postgresql":
        pytest.skip("Requires isolated PostgreSQL row locks")
    client, session, owner, numbers, _ = setup_pos
    numbers[prefix + "021"] = 4
    save_profile(client)
    assert client.put(PREFIX + "/link", json=link()).status_code == 200
    with SessionLocal.begin() as db:
        sibling = Branch(business_id=owner.business_id, name="Sucursal", slug="sucursal")
        db.add(sibling)
        db.add(Membership(auth_user_id=owner.user_id, role="owner", business_id=owner.business_id))
        db.flush()
        category = Category(business_id=owner.business_id, branch_id=sibling.id, name="Carta")
        db.add(category)
        db.flush()
        product = Product(business_id=owner.business_id, branch_id=sibling.id, category_id=category.id,
                          name="Producto", sku="PRODUCTO-SEDE", price=20)
        db.add(product)
        db.flush()
        local = replace(owner, branch_id=sibling.id)
        orders = (add_sale(db, tenant).id,
                  add_sale(db, dict(tenant, branch_id=sibling.id, product_id=product.id), number="SYN-2").id)
    session["user"] = local
    source = client.get(PREFIX + "/link").json()["business_connections"][0]
    saved = client.put(PREFIX + "/link/shared", json={"source_issuer_id": source["issuer_id"],
        "source_version": source["version"], "expected_version": 0, "confirmed_ruc": source["ruc"],
        "identity_confirmed": True, "establishment_code": "0014", "boleta_series": "B022", "factura_series": "F022"})
    assert saved.status_code == 200, saved.text
    barrier = Barrier(2)
    buyer = {"document_type": "RUC", "document_number": "20100070970", "name": "Cliente de prueba"} if kind == "01" else {}

    def sell(user, order_id):
        barrier.wait(timeout=10)
        with SessionLocal.begin() as db:
            doc, intent = reserve(db, user, order_id, key="local-retry", document_type=kind, customer=buyer)
            row_id, identity = doc.id, (doc.series, doc.number, doc.snapshot["issuer"]["establishment_code"])
        with SessionLocal.begin() as db:
            assert service.create_document(db, user, intent, "local-retry").id == row_id
        return identity

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(sell, (owner, local), orders))
    assert results == [(prefix + "021", 5, "0000"), (prefix + "022", 1, "0014")]


def test_optional_verification_note_on_commercial_profile(setup_pos):
    client, _, _, _, provider_calls = setup_pos
    body = profile()
    del body["verification_note"]
    endpoint = PREFIX + "/settings"
    unconfirmed = client.put(endpoint, json={**body, "verification_confirmed": False})
    assert unconfirmed.status_code == 422 and unconfirmed.json()["code"] == "TAX_PROFILE_CONFIRMATION_REQUIRED"
    created = client.put(endpoint, json=body)
    assert created.status_code == 200 and created.json()["issuer"]["verification_note"] == ""
    # Older clients still submit the note. A later client may omit it on edit.
    save_profile(client, expected_version=1, verification_note="Ficha RUC")
    edited = client.put(endpoint, json={**body, "expected_version": 2})
    assert edited.status_code == 200 and edited.json()["issuer"]["verification_note"] == "Ficha RUC"
    cleared = client.put(endpoint, json={**body, "expected_version": 3, "verification_note": ""})
    assert cleared.status_code == 200 and cleared.json()["issuer"]["verification_note"] == ""
    assert client.get(PREFIX + "/link").json()["profile_ready"]
    assert not provider_calls


def test_commercial_address_and_ubigeo_are_optional_and_preserved_on_edit(setup_pos):
    client, _, _, _, _ = setup_pos
    body = profile()
    original_address, original_ubigeo = body.pop("address"), body.pop("ubigeo")
    endpoint = PREFIX + "/settings"
    invalid = client.put(endpoint, json={**body, "ubigeo": "20010X"})
    assert invalid.status_code == 422
    created = client.put(endpoint, json=body)
    assert created.status_code == 200, created.text
    assert (created.json()["issuer"]["address"], created.json()["issuer"]["ubigeo"]) == ("", "")
    assert client.put(PREFIX + "/link", json=link()).status_code == 200
    version = client.get(endpoint).json()["issuer"]["version"]
    save_profile(client, expected_version=version)
    edited = client.put(endpoint, json={**body, "expected_version": version + 1})
    assert edited.status_code == 200, edited.text
    issuer = edited.json()["issuer"]
    assert (issuer["address"], issuer["ubigeo"]) == (original_address, original_ubigeo)


def test_owner_looks_up_first_issuer_from_deployed_directory(setup_pos, tmp_path, monkeypatch):
    client, _, _, _, provider_calls = setup_pos
    monkeypatch.delenv("FISCAL_PADRON_INDEX", raising=False)
    monkeypatch.setattr(padron, "__file__", str(tmp_path / "app/fiscal/padron.py"))
    index = tmp_path / ".sunat/ruc.sqlite3"
    index.parent.mkdir()
    with sqlite3.connect(index) as db:
        db.executescript("""
            CREATE TABLE source (publication TEXT);
            INSERT INTO source VALUES ('2026-11-28');
            CREATE TABLE taxpayer (ruc INTEGER, name TEXT);
            INSERT INTO taxpayer VALUES (20100070970, 'Restaurante de prueba S.A.C.');
        """)
    assert not client.get(PREFIX + "/link").json()["profile_ready"]
    response = client.post(PREFIX + "/identity-lookup", json={
        "usage": "issuer", "document_type": "RUC", "document_number": "20100070970",
    })
    assert response.status_code == 200
    assert response.json() == {"status": "found", "name": "Restaurante de prueba S.A.C.",
                               "source": "sunat_padron", "source_date": "2026-11-28"}
    assert provider_calls == []


def test_separate_environments_and_read_only_development_sample(setup_pos):
    client, _, _, numbers, calls = setup_pos
    save_profile(client)
    assert not client.get(PREFIX + "/sales-profile").json()["configured"]
    for env in ("development", "production"):
        assert not client.get(PREFIX + "/link", params={"environment": env}).json()["configured"]
        numbers["B021"] = 13 if env == "development" else 29
        result = client.put(PREFIX + "/link", json=link(env))
        assert result.status_code == 200, result.text
        assert result.json()["issuance_enabled"] == (env == "production")
        assert "token" not in result.text.lower()
        if env == "development":
            assert not client.get(PREFIX + "/sales-profile").json()["configured"]
            assert not client.get(PREFIX + "/link").json()["configured"]
    for kind in ("01", "03"):
        result = client.get(PREFIX + "/development-sample", params={"document_type": kind})
        assert result.status_code == 200, result.text
        assert result.json()["environment"] == "development"
        assert result.json()["total"] == "15.00"
    sales = client.get(PREFIX + "/sales-profile").json()
    assert sales["configured"] and sales["production_enabled"]
    assert calls == [(env, kind, series) for env in ("development", "production")
                     for kind, series in (("03", "B021"), ("01", "F021"))]
    with SessionLocal() as db:
        issuer = db.scalar(select(FiscalIssuer))
        assert issuer.provider_token_ciphertext != link()["persona_token"].encode()
        assert issuer_credentials(issuer).persona_token == link()["persona_token"]
        assert issuer_credentials(issuer, "development").persona_token == link("development")["persona_token"]
        assert {s.environment: s.last_number for s in db.scalars(select(FiscalSeries).where(
            FiscalSeries.series == "B021"))} == {"production": 29, "development": 13}
        assert not db.scalar(select(FiscalDocument.id))


def test_branch_series_collision_other_tenant_and_credential_scope(setup_pos, tenant):
    client, session, owner, _, _ = setup_pos
    save_profile(client)
    assert client.put(PREFIX + "/link", json=link()).status_code == 200
    with SessionLocal.begin() as db:
        branch = Branch(business_id=owner.business_id, name="Segunda", slug="segunda")
        db.add(branch)
        db.flush()
        sibling = branch.id
    session["user"] = replace(owner, branch_id=sibling)
    assert not client.get(PREFIX + "/link").json()["configured"]
    save_profile(client)
    assert client.put(PREFIX + "/link", json=link()).json()["code"] == "FISCAL_LINK_SERIES_CONFLICT"
    assert not client.get(PREFIX + "/link").json()["configured"]
    result = client.put(PREFIX + "/link", json=link(boleta_series="B022", factura_series=None))
    assert result.json()["configured"] and result.json()["factura_series"] is None
    with SessionLocal.begin() as db:
        first, second = list(db.scalars(select(FiscalIssuer).order_by(FiscalIssuer.id)))
        second.provider_token_ciphertext = first.provider_token_ciphertext
        with pytest.raises(ValueError, match="CREDENTIAL_UNAVAILABLE"):
            issuer_credentials(second)
    session["user"] = replace(owner, branch_id=tenant["other_branch_id"], business_id=tenant["other_business_id"])
    assert not client.get(PREFIX + "/settings").json()["configured"]
    save_profile(client)
    result = client.put(PREFIX + "/link", json=link(boleta_series="B024", factura_series=None))
    assert result.status_code == 409 and result.json()["code"] == "FISCAL_LINK_IDENTITY"
    session["user"] = owner
    assert client.get(PREFIX + "/link").json()["boleta_series"] == "B021"


def test_owner_role_regime_and_numbering_guards(setup_pos):
    client, session, owner, numbers, calls = setup_pos
    save_profile(client, tax_regime="NRUS")
    assert client.put(PREFIX + "/link", json=link()).json()["code"] == "FISCAL_LINK_REGIME"
    assert client.put(PREFIX + "/link", json=link(factura_series=None, identity_confirmed=False)).status_code == 422
    assert client.put(PREFIX + "/link", json=link(factura_series=None, confirmed_ruc="20000000001")).status_code == 422
    assert not calls
    form = link(factura_series=None)
    numbers["B021"] = 15
    assert client.put(PREFIX + "/link", json=form).status_code == 200
    numbers["B021"] = 14
    assert client.put(PREFIX + "/link", json=form).status_code == 200
    numbers["B021"] = 19
    assert client.put(PREFIX + "/link", json=form).json()["code"] == "FISCAL_LINK_NUMBERING"
    with SessionLocal() as db:
        assert db.scalar(select(FiscalSeries.last_number)) == 15
    remaining = len(calls)
    session["user"] = replace(owner, role="cashier", roles=("cashier",))
    assert client.put(PREFIX + "/link", json=form).status_code == 403
    assert client.put(PREFIX + "/settings", json=profile(expected_version=1)).status_code == 403
    assert client.get(PREFIX + "/development-sample").status_code == 403
    sales_issuer = client.get(PREFIX + "/sales-profile").json()["issuer"]
    assert sales_issuer["ruc"] == form["confirmed_ruc"]
    assert sales_issuer["series"] == [
        {"document_type": "03", "series": "B021", "enabled": True}]
    assert len(calls) == remaining
    session["user"] = owner
    assert client.get(PREFIX + "/link", headers={"X-Dev-Auth": "test-token"}).status_code == 403
    assert client.get(PREFIX + "/link", headers={"X-Integration-Token": "test"}).status_code == 403


def test_simultaneous_claims_of_provider_identity_are_serialized(setup_pos, tenant, monkeypatch):
    if engine.dialect.name != "postgresql":
        pytest.skip("Requires PostgreSQL transaction-scoped advisory locks")
    client, session, first, _, _ = setup_pos
    save_profile(client)
    second = replace(first, branch_id=tenant["other_branch_id"], business_id=tenant["other_business_id"])
    session["user"] = second
    save_profile(client)
    gate = Barrier(2)
    original = ApiSunatClient.check_connection

    def simultaneous(provider, kind, series):
        result = original(provider, kind, series)
        gate.wait(timeout=10)
        return result

    monkeypatch.setattr(ApiSunatClient, "check_connection", simultaneous)

    def enroll(actor, series):
        form = LinkInput.model_validate(link(boleta_series=series, factura_series=None))
        with SessionLocal() as db:
            try:
                return save_link(db, actor, FiscalSettings.from_env(), form)["configured"]
            except CodedHTTPException as exc:
                return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(enroll, (first, second), ("B121", "B221")))
    assert set(results) == {True, "FISCAL_LINK_IDENTITY"}
    with SessionLocal() as db:
        assert len(list(db.scalars(select(FiscalSeries)))) == 1


def test_context_advertises_only_the_cashiers_register_branches(setup_pos, tenant):
    _, _, owner, _, _ = setup_pos
    with SessionLocal.begin() as db:
        first_by_name = Branch(business_id=owner.business_id, slug="anexo", name="Anexo")
        db.add(first_by_name)
        db.flush()
        cashier = replace(owner, role="cashier", roles=("cashier",), branch_id=None,
                          branch_ids=(first_by_name.id, owner.branch_id), cash_register_ids=(tenant["register_id"],))
        result = restaurant_context(owner.business_id, cashier, db)
        assert result["fiscal_commercial_enabled"] and result["fiscal_sales_enabled"]
        assert result["fiscal_sales_branch_ids"] == [owner.branch_id]
        assert not result.get("fiscal_link_enabled")
