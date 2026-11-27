from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import Mock

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app import settings_api, staff_email
from app.auth import resolve_membership
from app.database import Base, SessionLocal
from app.models import Business, IdempotencyRecord, Invitation, Membership, StaffEmailConfirmation, StaffMember, utcnow
from app.settings_service import hash_pin, lock_staff_business
from app.staff_pin import assign_pin

BASE = "/api/v1"
MEMBERS = BASE + "/settings/members"
CONFIRM = BASE + "/staff-invitations/confirm"
PASSWORD = "Sample-Staff-1234"


def headers(auth, key):
    return {**auth, "Idempotency-Key": key}


def create(client, tenant, auth, key, **fields):
    fields = {"first_name": "Ana", "last_name": "Lima", "pin": "0234", "roles": [],
              "branch_ids": [tenant["branch_id"]], **fields}
    return client.post(MEMBERS, headers=headers(auth, key), json=fields)


@pytest.fixture
def mailbox(monkeypatch):
    sent = []
    def deliver(email, member_id, token, code, business):
        sent.append({"email": email, "invitation_id": member_id, "token": token, "code": code})
        return "sent"
    monkeypatch.setattr(settings_api, "_deliver_staff_invitation", deliver)
    return sent


def proof(message):
    return {k: message[k] for k in ("email", "code")}


def test_scope_replay_resend_confirm_and_revoke(client, tenant, auth_headers, mailbox, monkeypatch):
    accounts = []
    def provider(email, hashed, member_id):
        assert staff_email.PasswordHasher().verify(hashed, PASSWORD)
        accounts.append(email)
        return f"user-{len(accounts)}", bool(len(accounts) > 1)
    monkeypatch.setattr(staff_email, "provider_identity", provider)
    address = "employee@example.com"
    fields = dict(email_access=True, email=address, initial_password=PASSWORD)
    first = create(client, tenant, auth_headers, "create-1", **fields)
    assert first.status_code == 201, first.text
    body = first.json()
    assert body["email_status"] == "pending" and body["invitation"]["delivery_status"] == "sent"
    assert create(client, tenant, auth_headers, "create-1", **fields).json() == body and len(mailbox) == 1
    different = create(client, tenant, auth_headers, "create-1", **{**fields, "initial_password": "Different-1234!"})
    assert different.status_code == 409 and len(mailbox) == 1
    url = MEMBERS + f"/{body['id']}"
    with SessionLocal.begin() as db:
        row = db.get(StaffEmailConfirmation, body["id"])
        assert row.token_hash != mailbox[0]["token"] and row.code_hash != mailbox[0]["code"]
        row.issued_at = utcnow() - timedelta(minutes=2)
        receipt = db.scalar(select(IdempotencyRecord)).response_body
        assert PASSWORD not in str(receipt) and "password_hash" not in str(receipt)
    resend = client.post(url + "/resend-confirmation", headers=headers(auth_headers, "resend"))
    assert resend.status_code == 200 and len(mailbox) == 2
    assert client.post(url + "/resend-confirmation", headers=headers(auth_headers, "resend")).json() == resend.json()
    assert client.post(CONFIRM, json={"token": mailbox[0]["token"]}).status_code == 400
    assert client.post(CONFIRM, json=proof(mailbox[1])).json() == {
        "status": "confirmed", "existing_account": False, "business_id": tenant["business_id"], "email": address}
    assert client.post(CONFIRM, json={"token": mailbox[1]["token"]}).status_code == 400
    confirmed = client.get(url, headers=auth_headers).json()
    assert confirmed["email_status"] == "confirmed"
    reset = Mock()
    monkeypatch.setattr(settings_api, "send_password_reset", reset)
    for _ in range(2):
        assert client.post(url + "/request-password-reset", headers=headers(auth_headers, "reset")).status_code == 200
    reset.assert_called_once_with(address)
    # The same provider account has an independent membership in a second tenant.
    with SessionLocal.begin() as db:
        db.add(Membership(auth_user_id="user-1", email=address, business_id=tenant["other_business_id"], role="waiter"))
    change = client.patch(url, headers=headers(auth_headers, "update"), json={
        "expected_version": confirmed["version"], "email": "other@example.com", "initial_password": PASSWORD})
    assert change.status_code == 200 and change.json()["email_status"] == "pending", change.text
    with SessionLocal() as db:
        with pytest.raises(HTTPException):
            resolve_membership(db, "user-1", tenant["business_id"])
        assert resolve_membership(db, "user-1", tenant["other_business_id"]).role == "waiter"
    archive = client.request("DELETE", url, headers=headers(auth_headers, "archive"),
                             json={"expected_version": change.json()["version"]})
    assert archive.status_code == 200
    assert client.post(CONFIRM, json={"token": mailbox[-1]["token"]}).status_code == 400
    assert len(accounts) == 1


def test_code_attempt_limit_and_proof_stays_out_of_errors(client, tenant, auth_headers, mailbox, monkeypatch):
    create(client, tenant, auth_headers, "create", email_access=True, email="member@example.com", initial_password=PASSWORD)
    sent = mailbox[0]
    wrong = "222222" if sent["code"] != "222222" else "333333"
    for _ in range(5):
        assert client.post(CONFIRM, json={"email": sent["email"], "code": wrong}).status_code == 400
    assert client.post(CONFIRM, json=proof(sent)).status_code == 400
    for _ in range(6):
        assert client.post(CONFIRM, json=proof(sent)).status_code == 400
    assert client.post(CONFIRM, json=proof(sent)).status_code == 429
    monkeypatch.setattr(staff_email, "provider_identity", lambda *args: ("existing", True))
    assert client.post(CONFIRM, json={"token": sent["token"]}).json()["existing_account"] is True
    malformed = client.post(CONFIRM, json={"token": sent["token"], "code": wrong})
    assert malformed.status_code == 422 and sent["token"] not in malformed.text and wrong not in malformed.text


def test_legacy_pin_collision_names_and_pending_password(client, tenant, auth_headers):
    with SessionLocal.begin() as db:
        old = StaffMember(business_id=tenant["business_id"], first_name="Antiguo", pin_hash=hash_pin("6231"))
        db.add(old)
    dup = create(client, tenant, auth_headers, "duplicate", pin="6231")
    assert dup.status_code == 409 and "ya está en uso" in dup.json()["detail"]
    missing = create(client, tenant, auth_headers, "missing", email_access=True, email="new@example.com")
    assert missing.status_code == 422
    for fields in ({"last_name": " "}, {"first_name": " "}, {"pin": "abc1"}):
        assert create(client, tenant, auth_headers, "invalid", **fields).status_code == 422
    new = create(client, tenant, auth_headers, "create")
    assert new.status_code == 201
    assert client.patch(MEMBERS + f"/{new.json()['id']}", headers=headers(auth_headers, "duplicate-edit"),
                        json={"expected_version": 1, "pin": "6231"}).status_code == 409


def test_simultaneous_assignment_has_one_winner(tmp_path):
    engine = create_engine(f"sqlite+pysqlite:///{(tmp_path / 'pin.db').as_posix()}", connect_args={"timeout": 10})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    with sessions.begin() as db:
        db.add(Business(slug="test", name="Restaurante"))
    def assign(i):
        try:
            with sessions.begin() as db:
                lock_staff_business(db, 1)
                member = StaffMember(business_id=1, first_name=str(i))
                assign_pin(db, member, "1234")
                db.add(member)
            return 201
        except HTTPException as exc:
            return exc.status_code
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(assign, (1, 2))) == [201, 409]
    finally:
        engine.dispose()


def test_provider_preserves_existing_password(monkeypatch):
    from app.config import get_settings
    cfg = get_settings()
    monkeypatch.setattr(cfg, "supabase_url", "https://auth.example.test")
    monkeypatch.setattr(cfg, "supabase_service_role_key", "test-key")
    calls = []
    def handle(request):
        calls.append(request.method)
        if request.method == "POST":
            return httpx.Response(422, json={"code": "email_exists"})
        assert request.method == "GET" and request.url.params["filter"] == "member@example.test"
        return httpx.Response(200, json={"users": [{"email": "member@example.test", "id": "user", "email_confirmed_at": "today"}]})
    client = httpx.Client
    monkeypatch.setattr(staff_email.httpx, "Client", lambda **kw: client(**kw, transport=httpx.MockTransport(handle)))
    assert staff_email.provider_identity("member@example.test", "hash", 1) == ("user", True)
    assert calls == ["POST", "GET"]

def test_cross_business_codes_select_only_the_matching_invitation(client, tenant, auth_headers, mailbox, monkeypatch):
    email = "two@example.com"
    monkeypatch.setattr(staff_email, "provider_identity", lambda *args: ("same-person", True))
    codes = iter([123456, 234567])
    monkeypatch.setattr(staff_email.secrets, "randbelow", lambda bound: next(codes))
    assert create(client, tenant, auth_headers, "create-a", email=email, email_access=True,
                  initial_password=PASSWORD).status_code == 201
    other = {**tenant, "branch_id": tenant["other_branch_id"]}
    other_headers = {**auth_headers, "X-Business-Id": str(tenant["other_business_id"]),
                     "X-Branch-Id": str(tenant["other_branch_id"])}
    assert create(client, other, other_headers, "create-b", email=email, email_access=True,
                  initial_password=PASSWORD).status_code == 201
    assert client.post(CONFIRM, json=proof(mailbox[1])).status_code == 200
    with SessionLocal() as db:
        assert db.get(StaffMember, mailbox[0]["invitation_id"]).auth_user_id is None
        assert db.get(StaffMember, mailbox[1]["invitation_id"]).auth_user_id == "same-person"
    assert client.post(CONFIRM, json=proof(mailbox[0])).status_code == 200

def test_pending_legacy_invite_requires_initial_password_and_old_link_is_cancelled(client, tenant, auth_headers, mailbox):
    with SessionLocal.begin() as db:
        email = "legacy@example.com"
        m = StaffMember(business_id=tenant["business_id"], first_name="Ana", last_name="Lima",
                        email=email, email_access=True)
        db.add(m)
        db.flush()
        member_id = m.id
        invite = Invitation(business_id=m.business_id, email=email, role="waiter",
                            token_hash="a" * 64, expires_at=utcnow() + timedelta(days=7), created_by="manager")
        db.add(invite)
    url = MEMBERS + f"/{member_id}"
    assert client.get(url, headers=auth_headers).json()["requires_initial_password"]
    reply = client.patch(url, headers=headers(auth_headers, "upgrade-old"), json={
        "email": email, "initial_password": PASSWORD, "expected_version": 1})
    assert reply.status_code == 200 and reply.json()["requires_initial_password"] is False
    with SessionLocal() as db:
        assert db.scalar(select(Invitation.status)) == "superseded"
    assert len(mailbox) == 1


def test_msg_has_branded_button_and_plaintext_code_without_password(monkeypatch):
    from app.config import get_settings
    cfg = get_settings()
    for key, value in {"smtp_host": "relay.test", "smtp_port": 587, "smtp_from": "staff@example.com",
                       "pos_public_base_url": "https://pos.example.com"}.items():
        monkeypatch.setattr(cfg, key, value)
    delivered = []
    class Relay:
        def __init__(self, *args, **kwargs):
            self.secure = False
        def __enter__(self):
            return self
        def __exit__(self, *_):
            return False
        def starttls(self, context):
            self.secure = True
        def send_message(self, message):
            assert self.secure
            delivered.append(message)
    monkeypatch.setattr(staff_email.smtplib, "SMTP", Relay)
    assert staff_email.deliver_confirmation("to@example.com", 2, "token-test", "234567", "Mesa & Bar") == "sent"
    msg = delivered[0]
    assert msg["To"] == "to@example.com" and "Escalar AI POS" in msg["From"]
    assert "234567" in msg.get_body(preferencelist=("plain",)).get_content()
    html = msg.get_body(preferencelist=("html",)).get_content()
    assert "/brand/escalar-wordmark-v1.png" in html and "staff_token=token-test" in html and "Mesa &amp; Bar" in html
