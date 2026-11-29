from dataclasses import replace
from datetime import date
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select

from app.auth import AuthContext, get_current_user
from app.database import SessionLocal
from app.fiscal.api import router
from app.fiscal.identity import limit_lookups, lookup_dni
from app.fiscal.models import FiscalDocument, FiscalIssuer
from app.fiscal.padron import lookup_ruc
from app.models import Order, utcnow
from scripts.fiscal_padron import index_archive


def test_padron_import_and_failed_replacement(tmp_path, monkeypatch):
    release = date(2026, 11, 28)
    destination = tmp_path / "ruc.sqlite"
    monkeypatch.setenv("FISCAL_PADRON_INDEX", str(destination))
    assert lookup_ruc("20777777777")["status"] == "unavailable"
    source = tmp_path / "official-format.zip"
    with ZipFile(source, "w") as archive:
        entry = ZipInfo("padron_reducido_ruc.txt", (2026, 11, 28, 2, 3, 4))
        header = "RUC|NOMBRE O RAZÓN SOCIAL|ESTADO DEL CONTRIBUYENTE|\n"
        rows = [(20777777777, "Restaurante Ñandú"), (20888888888, "Primera razón"), (20888888888, "Otra razón")]
        payload = "".join(f"{ruc}|{name}|ACTIVO|" + "-|" * 12 + "\n" for ruc, name in rows)
        archive.writestr(entry, (header + payload).encode("latin-1"), compress_type=ZIP_DEFLATED)
    assert index_archive(source, release, destination, 3) == (3, 0)
    found = lookup_ruc("20777777777")
    assert found == {"status": "found", "name": "Restaurante Ñandú", "source": "sunat_padron",
                     "source_date": "2026-11-28"}
    assert lookup_ruc("20888888888")["status"] == "ambiguous"
    assert lookup_ruc("00000000000")["status"] == "not_found"
    with pytest.raises(ValueError):
        index_archive(source, release, destination, 4)
    assert lookup_ruc("20777777777") == found


def test_accepted_dni_is_exact_scoped_and_unambiguous(tenant):
    user = AuthContext("synthetic", "owner", tenant["business_id"], tenant["branch_id"])
    foreign = replace(user, business_id=tenant["other_business_id"], branch_id=tenant["other_branch_id"])
    with SessionLocal.begin() as db:
        def sale(actor):
            tenant = dict(business_id=actor.business_id, branch_id=actor.branch_id)
            issuer = FiscalIssuer(**tenant, environment="development", ruc="20100070970", legal_name="Restaurante",
                                  address="Calle 1", ubigeo="150101", tax_regime="RMT", verification_note="prueba",
                                  verified_at=utcnow())
            order = Order(**tenant, channel="delivery", number=f"TEST-{actor.branch_id}")
            db.add_all([issuer, order])
            db.flush()
            return issuer, order

        issuer, order = sale(user)
        other_issuer, other_order = sale(foreign)

        def add(issuer, order, serial, name, *, provider="ACEPTADO", env="development", kind="03", id_type="DNI"):
            db.add(FiscalDocument(business_id=issuer.business_id, branch_id=issuer.branch_id,
                issuer_id=issuer.id, order_id=order.id, environment=env, ruc=issuer.ruc, document_type=kind,
                series="B001", number=serial, file_name=f"prueba-{serial}", local_status="accepted", provider_status=provider,
                snapshot={"customer": {"document_type": id_type, "document_number": "00000123", "name": name}},
                preview_hash="0", request_fingerprint="0", idempotency_key=str(serial), created_by="test"))
            db.flush()

        add(issuer, order, 1, "Cliente sin nombre")
        add(other_issuer, other_order, 2, "Otra sucursal")
        add(issuer, order, 3, "Otro ambiente", env="mock")
        add(issuer, order, 4, "Nota de crédito", kind="07")
        add(issuer, order, 5, "Rechazado", provider="RECHAZADO")
        add(issuer, order, 6, "Otro tipo", id_type="RUC")
        assert lookup_dni(db, user, "00000123")["status"] == "not_found"
        add(issuer, order, 7, "Ana  Pérez")
        add(issuer, order, 8, "Ana Pérez")
        assert lookup_dni(db, user, "00000123") == {
            "status": "found", "name": "Ana Pérez", "source": "restaurant_history", "source_date": None}
        assert lookup_dni(db, foreign, "00000123")["name"] == "Otra sucursal"
        add(issuer, order, 9, "Otro Nombre")
        assert lookup_dni(db, user, "00000123")["status"] == "ambiguous"
        assert db.scalar(select(func.count(FiscalDocument.id))) == 9


def test_identity_route_requires_order_in_scope_and_human_permission(tenant, monkeypatch, tmp_path):
    monkeypatch.setenv("FISCAL_LOCAL_ENABLED", "true")
    monkeypatch.setenv("FISCAL_PADRON_INDEX", str(tmp_path / "absent.db"))
    owner = AuthContext("owner", "owner", tenant["business_id"], tenant["branch_id"], staff_member_id=3, device_id=111)
    with SessionLocal.begin() as db:
        order = Order(business_id=owner.business_id, branch_id=owner.branch_id, channel="delivery", number="SYN-123")
        db.add(order)
        db.flush()
        order_id = order.id
    user = owner
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: user
    endpoint = "/api/v1/fiscal/identity-lookup"
    lookup = {"usage": "buyer", "document_type": "DNI", "document_number": "00000123", "order_id": order_id}
    issuer = {"usage": "issuer", "document_type": "RUC", "document_number": "20100070970"}
    with TestClient(app, client=("127.0.0.1", 60002)) as client:
        response = client.post(endpoint, json=lookup)
        assert response.json()["status"] == "not_found"
        assert response.headers["cache-control"] == "no-store"
        assert client.post(endpoint, json=issuer).json()["status"] == "unavailable"
        assert client.post(endpoint, json={**issuer, "document_number": "0"}).status_code == 422
        assert client.post(endpoint, json={**lookup, "order_id": None}).status_code == 422
        assert client.post(endpoint, json=issuer, headers={"X-Integration-Token": "fixture"}).status_code == 403
        user = replace(owner, business_id=tenant["other_business_id"], branch_id=tenant["other_branch_id"])
        assert client.post(endpoint, json=lookup).status_code == 404
        user = replace(owner, role="cashier")
        assert client.post(endpoint, json=issuer).status_code == 403


def test_identity_burst_has_a_finite_window(monkeypatch):
    from fastapi import HTTPException
    user = AuthContext("local", "cashier", 50, 19, staff_member_id=902, device_id=79)
    monkeypatch.setattr("app.fiscal.identity._windows", {})
    monkeypatch.setattr("app.fiscal.identity.monotonic", lambda: 100)
    for _ in range(40):
        limit_lookups(user)
    with pytest.raises(HTTPException) as exc:
        limit_lookups(user)
    assert exc.value.status_code == 429 and "Retry-After" in exc.value.headers
    monkeypatch.setattr("app.fiscal.identity.monotonic", lambda: 160)
    limit_lookups(user)
