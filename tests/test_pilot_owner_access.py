from secrets import randbelow
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import Column, MetaData, String, Table, func, select

from app.config import get_settings
from app.database import SessionLocal, engine
from app.models import Branch, Business, StaffMember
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
