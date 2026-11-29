from dataclasses import replace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.auth import get_current_user
from app.database import SessionLocal
from app.fiscal.api import router
from app.fiscal import service
from app.fiscal.models import FiscalDocument, FiscalSeries, FiscalTaxProfile
from test_fiscal_core import actor
from test_fiscal_pilot import pilot


def test_owner_can_update_delivery_tax_without_changing_emitter_series_or_orders(pilot, actor):
    app = FastAPI()
    app.include_router(router)
    def as_role(role):
        app.dependency_overrides[get_current_user] = lambda: replace(actor, role=role, roles=(role,))

    numbers = select(FiscalSeries.series, FiscalSeries.last_number, FiscalSeries.enabled)
    with SessionLocal() as db:
        before = db.execute(numbers).all()
        issuer = service.issuer_for(db, actor)
        initial_ruc, version = issuer.ruc, issuer.version
    url = "/api/v1/fiscal/tax-treatment"
    payload = dict(expected_version=version, products={"affectation": "10", "tax_rate": "18.00"},
                   delivery={"affectation": "30", "tax_rate": "0.00"}, verification_confirmed=True,
                   verification_note="Verificación de prueba por el dueño.", reduced_rate_verified=False)
    with TestClient(app) as client:
        as_role("cashier")
        assert client.patch(url, json=payload).status_code == 403
        as_role("owner")
        assert client.patch(url, json={**payload, "ruc": "20999999991"}).status_code == 422
        assert client.patch(url, json={**payload, "verification_confirmed": False}).status_code == 422
        assert client.patch(url, json={**payload, "products": {"affectation": "10", "tax_rate": "10.50"}}).status_code == 422
        assert client.patch(url, json=payload).status_code == 200
        assert client.patch(url, json=payload).status_code == 409
    with SessionLocal() as db:
        issuer = service.issuer_for(db, actor)
        assert issuer.version == version + 1 and issuer.ruc == initial_ruc
        assert issuer.tax_profiles["delivery"] == {"affectation": "30", "tax_rate": "0.00"}
        assert db.execute(numbers).all() == before
        assert db.scalar(select(FiscalTaxProfile.id).where(FiscalTaxProfile.revision == issuer.version))
        assert db.scalar(select(FiscalDocument.id)) is None
