from datetime import timedelta
from secrets import randbelow
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import Column, MetaData, String, Table, func, select

from app.config import get_settings
from app.database import SessionLocal, engine
from app.models import Branch, Business, Invitation, Membership, StaffMember, utcnow
from app.schemas import StaffMemberCreate
from scripts import bootstrap_pilot_owner as bootstrap
from scripts.isolated_pilot import BRANCH_SLUG, BUSINESS_SLUG
from test_agent_device_access import activate, csrf_headers


def test_owner_uses_standard_one_time_device_activation_and_pin(client, monkeypatch, capsys):
    monkeypatch.setattr(get_settings(), "pos_public_base_url", "https://pos-piloto.example")
    version_table = Table("alembic_version", MetaData(), Column("version_num", String, primary_key=True))
    version_table.create(engine)
    try:
        with SessionLocal.begin() as db:
            db.add(Business(id=1, name="Emisor de prueba", slug=BUSINESS_SLUG))
            db.flush()
            db.add(Branch(id=1, business_id=1, name="Principal", slug=BRANCH_SLUG))
        pin = f"{randbelow(10000):04d}"
        person = StaffMemberCreate(first_name="Persona", last_name="Sintética", pin=pin, branch_ids=[1])
        with SessionLocal() as db:
            original = bootstrap.initial_link(db, person)
            wrong = person.model_copy(update={"first_name": "Otra"})
            with pytest.raises(ValueError, match="PILOT_OWNER_ALREADY_EXISTS"):
                bootstrap.initial_link(db, wrong)
            replacement = bootstrap.initial_link(db, person)
            assert db.scalar(select(func.count()).select_from(StaffMember)) == 1
        previous_token = parse_qs(urlsplit(original).fragment)["token"][0]
        token = parse_qs(urlsplit(replacement).fragment)["token"][0]
        assert activate(client, previous_token).status_code == 410
        assert activate(client, token).status_code == 200
        assert activate(client, token, key="second-device").status_code == 410
        login = client.post("/api/v1/auth/devices/login", headers=csrf_headers(client), json={"pin": pin})
        assert login.status_code == 200
        assert client.get("/api/v1/auth/devices/session").json()["user"]["roles"] == ["owner"]
        with SessionLocal() as db, pytest.raises(ValueError, match="PILOT_DEVICE_ALREADY_ACTIVATED"):
            bootstrap.initial_link(db, person)
        assert not capsys.readouterr().out
    finally:
        version_table.drop(engine)


def test_bootstrap_requires_an_interactive_private_console(monkeypatch):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    with pytest.raises(SystemExit, match="consola privada"):
        bootstrap.main()


@pytest.fixture
def private_pilot(monkeypatch):
    monkeypatch.setattr(get_settings(), "pos_public_base_url", "https://escalar-fiscal-piloto.vercel.app")
    version = Table("alembic_version", MetaData(), Column("version_num", String, primary_key=True))
    version.create(engine)
    try:
        with SessionLocal.begin() as db:
            db.add(Business(id=1, name="Emisor de prueba", slug=BUSINESS_SLUG))
            db.flush()
            db.add(Branch(id=1, business_id=1, name="Principal", slug=BRANCH_SLUG))
        yield
    finally:
        version.drop(engine)


def test_existing_email_invite_accepts_only_the_selected_identity_once(private_pilot, client, capsys):
    email = "owner@example.test"
    with SessionLocal() as db:
        first = bootstrap.existing_account_link(db, email)
        with pytest.raises(ValueError, match="INVITATION_REQUIRES_REVIEW"):
            bootstrap.existing_account_link(db, "second@example.test")
        second = bootstrap.existing_account_link(db, " OWNER@example.test ")
        assert db.scalar(select(func.count()).select_from(Membership)) == 0
        assert db.scalar(select(func.count()).select_from(StaffMember)) == 0
    assert not capsys.readouterr().out
    location = urlsplit(second)
    assert location.path == "/invitacion" and location.query == ""
    token = parse_qs(location.fragment)["piloto"][0]
    old = parse_qs(urlsplit(first).fragment)["piloto"][0]
    headers = {"X-Dev-Auth": "test-token", "X-Dev-User": "already-in-auth", "X-Dev-Email": email}
    path = "/api/v1/invitations/accept"
    assert client.post(path, headers=headers, json={"token": old}).status_code == 404
    other = {**headers, "X-Dev-User": "different-sub", "X-Dev-Email": "other@example.test"}
    assert client.post(path, headers=other, json={"token": token}).status_code == 403
    assert client.post(path, headers=headers, json={"token": token}).json() == {
        "status": "accepted", "business_id": 1, "branch_id": 1, "role": "owner"
    }
    assert client.post(path, headers=headers, json={"token": token}).status_code == 404
    with SessionLocal() as db:
        membership = db.scalars(select(Membership)).one()
        assert (membership.auth_user_id, membership.business_id, membership.branch_id) == ("already-in-auth", 1, 1)
        assert db.scalar(select(func.count()).select_from(StaffMember)) == 0
        with pytest.raises(ValueError, match="PILOT_OWNER_ALREADY_EXISTS"):
            bootstrap.existing_account_link(db, email)


def test_owner_login_methods_do_not_introduce_a_second_owner(private_pilot):
    person = StaffMemberCreate(first_name="Persona", last_name="Sintética", pin="5906", branch_ids=[1])
    with SessionLocal() as db:
        bootstrap.existing_account_link(db, "mail@example.test")
        with pytest.raises(ValueError, match="PILOT_OWNER_ALREADY_EXISTS"):
            bootstrap.initial_link(db, person)
    with SessionLocal.begin() as db:
        db.scalars(select(Invitation)).one().status = "revoked"
    with SessionLocal() as db:
        bootstrap.initial_link(db, person)
        with pytest.raises(ValueError, match="PILOT_OWNER_ALREADY_EXISTS"):
            bootstrap.existing_account_link(db, "mail@example.test")


def test_existing_email_invite_rejects_nonpilot_destination(private_pilot, monkeypatch):
    monkeypatch.setattr(get_settings(), "pos_public_base_url", "https://another.example.test")
    with SessionLocal() as db, pytest.raises(ValueError, match="PILOT_PRIVATE_LINK_ORIGIN_MISMATCH"):
        bootstrap.existing_account_link(db, "owner@example.test")
    with SessionLocal() as db:
        assert not db.scalar(select(Invitation.id))


def test_expired_private_mail_link_does_not_create_membership(private_pilot, client):
    with SessionLocal() as db:
        link = bootstrap.existing_account_link(db, "owner@example.test")
        invite = db.scalars(select(Invitation)).one()
        assert timedelta(minutes=9) < invite.expires_at - invite.created_at < timedelta(minutes=11)
        invite.expires_at = utcnow() - timedelta(seconds=1)
        db.commit()
    token = parse_qs(urlsplit(link).fragment)["piloto"][0]
    result = client.post("/api/v1/invitations/accept", json={"token": token}, headers={
        "X-Dev-Auth": "test-token", "X-Dev-Email": "owner@example.test", "X-Dev-User": "existing"
    })
    assert result.status_code == 410
    with SessionLocal() as db:
        assert db.scalar(select(Membership.id)) is None
