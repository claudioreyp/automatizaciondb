"""A private invitation is the only authority for initial PIN enrollment."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
import json
import secrets
from threading import Barrier
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import Column, MetaData, String, Table, create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.database import Base, SessionLocal, get_db
from app.fiscal import pilot_owner as owner
from app.fiscal.pilot_scope import BUSINESS_SLUG, BRANCH_SLUG, POS_ORIGIN
from app.fiscal.config import FiscalSettings
from app.main import private_password_reset_responses, redact_validation_secrets
from app.models import (AuditEvent, Branch, Business, IdempotencyRecord, Invitation, Membership, PairedDevice,
                        StaffMember, StaffMemberRole, utcnow)
from app.settings_service import verify_pin_hash
from scripts import bootstrap_pilot_owner as bootstrap
from test_agent_device_access import activate
from test_pilot_owner_access import private_pilot

PATH = "/api/v1/fiscal/pilot/first-access"


@pytest.fixture
def paused(private_pilot, monkeypatch):
    settings = FiscalSettings(enabled=True, production_scope=(1, 1))
    monkeypatch.setattr(FiscalSettings, "from_env", classmethod(lambda cls: settings))
    # Only our disposable database stands in for the dedicated PostgreSQL host.
    monkeypatch.setattr(owner, "check_database", lambda connection: None)
    return settings


def local_app():
    app = FastAPI()
    app.middleware("http")(private_password_reset_responses)
    app.add_exception_handler(RequestValidationError, redact_validation_secrets)
    app.include_router(owner.router, prefix="/api/v1/fiscal")
    return app


def request_for(url):
    assert urlsplit(url).path == "/primer-acceso" and not urlsplit(url).query
    token = parse_qs(urlsplit(url).fragment)["token"][0]
    return ({"token": token, "first_name": "Titular", "last_name": "De prueba", "pin": "5917"},
            {"Origin": POS_ORIGIN, "Idempotency-Key": str(uuid4())})


def test_private_invitation_recovery_and_normal_activation(paused, client):
    with SessionLocal() as db:
        body, headers = request_for(owner.first_access_link(db))
        with pytest.raises(ValueError, match="ALREADY_EXISTS"):
            owner.first_access_link(db)
        with pytest.raises(ValueError, match="OWNER_ALREADY_EXISTS"):
            bootstrap.existing_account_link(db, "another@example.test")
    ordinary = client.post("/api/v1/invitations/accept", headers={"X-Dev-Auth": "test-token", "X-Dev-Email": "owner@example.test"},
                           json={"token": body["token"]})
    assert ordinary.status_code == 404
    assert activate(client, body["token"]).status_code == 410
    with TestClient(local_app()) as web:
        assert web.post(PATH, json=body, headers={**headers, "Origin": "https://other.example"}).status_code == 403
        assert web.post(PATH, json={**body, "token": secrets.token_urlsafe(40)}, headers=headers).status_code == 410
        malformed = web.post(PATH, json={**body, "pin": "secret-value", "other": body["token"]}, headers=headers)
        assert malformed.status_code == 422 and body["token"] not in malformed.text and "secret-value" not in malformed.text
        first = web.post(PATH, json=body, headers=headers)
        assert first.status_code == 200, first.text
        assert first.headers["cache-control"] == "no-store"
        assert urlsplit(first.json()["url"]).path == "/activar-dispositivo"
        assert web.post(PATH, json=body, headers=headers).json() == first.json()
        for wrong in ({"pin": "0000"}, {"first_name": "Otro"}):
            assert web.post(PATH, json={**body, **wrong}, headers=headers).status_code == 410
        assert web.post(PATH, json=body, headers={**headers, "Idempotency-Key": str(uuid4())}).status_code == 410
        device_token = parse_qs(urlsplit(first.json()["url"]).fragment)["token"][0]
        assert web.post(PATH, json={**body, "token": device_token}, headers=headers).status_code == 410
        assert activate(client, device_token).status_code == 200
        assert web.post(PATH, json=body, headers=headers).status_code == 410
    with SessionLocal() as db:
        member = db.scalars(select(StaffMember)).one()
        assert verify_pin_hash(member.pin_hash, body["pin"]) and member.pin_hash != body["pin"]
        assert db.scalars(select(StaffMemberRole.role)).one() == "owner"
        device = db.scalars(select(PairedDevice)).one()
        assert device.paired_at is not None
        assert db.scalar(select(Membership.id)) is None
        invite = db.scalars(select(Invitation)).one()
        assert device.pairing_expires_at <= invite.expires_at
        assert invite.token_hash == owner.capability_hash(body["token"]) and invite.status == owner.USED
        stored = json.dumps(list(db.scalars(select(IdempotencyRecord.response_body))) +
                            list(db.scalars(select(AuditEvent.payload))))
        assert body["token"] not in stored and device_token not in stored


def test_revoked_owner_cannot_recover_pending_device(paused):
    with SessionLocal() as db:
        body, headers = request_for(owner.first_access_link(db))
    with TestClient(local_app()) as web:
        assert web.post(PATH, json=body, headers=headers).status_code == 200
        with SessionLocal.begin() as db:
            db.scalars(select(StaffMemberRole)).one().role = "cashier"
        assert web.post(PATH, json=body, headers=headers).status_code == 410


def test_expiration_existing_owner_normal_invitation_and_scope(paused, monkeypatch):
    with SessionLocal() as db, TestClient(local_app()) as web:
        body, headers = request_for(owner.first_access_link(db))
        monkeypatch.setattr(FiscalSettings, "from_env", classmethod(lambda cls: replace(paused, production_issuance_enabled=True)))
        assert web.post(PATH, json=body, headers=headers).status_code == 404
        monkeypatch.setattr(FiscalSettings, "from_env", classmethod(lambda cls: paused))
        inv = db.scalars(select(Invitation)).one()
        inv.expires_at = utcnow() - timedelta(seconds=1)
        db.commit()
        assert web.post(PATH, json=body, headers=headers).status_code == 410
        link = bootstrap.existing_account_link(db, "existing@example.test")
        raw = parse_qs(urlsplit(link).fragment)["piloto"][0]
        assert web.post(PATH, json={**body, "token": raw}, headers=headers).status_code != 200
        with pytest.raises(ValueError, match="ALREADY_EXISTS"):
            owner.first_access_link(db)
        secret = secrets.token_urlsafe(40)
        inv.token_hash = owner.capability_hash(secret)
        inv.expires_at = utcnow() + timedelta(minutes=2)
        db.commit()
        assert web.post(PATH, json={**body, "token": secret}, headers=headers).status_code == 409
        assert db.scalar(select(StaffMember.id)) is None


def test_rejects_foreign_database_even_with_right_url(private_pilot, monkeypatch):
    monkeypatch.setattr(FiscalSettings, "from_env", classmethod(lambda cls: FiscalSettings(enabled=True, production_scope=(1, 1))))
    with SessionLocal() as db, pytest.raises(RuntimeError, match="DATABASE_MISMATCH"):
        owner.first_access_link(db)


def test_two_simultaneous_claimants_cannot_create_two_owners(paused, tmp_path):
    disk = create_engine(f"sqlite:///{(tmp_path / 'pilot.db').as_posix()}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(disk)
    Table("alembic_version", MetaData(), Column("version_num", String, primary_key=True)).create(disk)
    sessions = sessionmaker(bind=disk, expire_on_commit=False, autoflush=False)
    def local_db():
        with sessions() as db:
            yield db
    with sessions() as db:
        db.add(Business(id=1, slug=BUSINESS_SLUG, name="Test"))
        db.flush()
        db.add(Branch(id=1, business_id=1, slug=BRANCH_SLUG, name="Test"))
        db.commit()
        body, headers = request_for(owner.first_access_link(db))
    app = local_app()
    app.dependency_overrides[get_db] = local_db
    start = Barrier(2)
    def claimant(name):
        with TestClient(app) as web:
            start.wait(timeout=10)
            return web.post(PATH, json={**body, "first_name": name}, headers={**headers, "Idempotency-Key": str(uuid4())}).status_code
    try:
        with ThreadPoolExecutor(2) as pool:
            assert sorted(pool.map(claimant, ["Primero", "Segundo"])) == [200, 410]
        with sessions() as db:
            assert db.scalar(select(func.count()).select_from(StaffMember)) == 1
            assert db.scalar(select(func.count()).select_from(PairedDevice)) == 1
    finally:
        disk.dispose()
