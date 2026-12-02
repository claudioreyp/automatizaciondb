from concurrent.futures import ThreadPoolExecutor
import os

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import NoResultFound

from app import pilot_qz_identity as pilot
from app.qz_signing import qz_connection_settings


def test_pilot_source_never_serves_other_installations(monkeypatch):
    monkeypatch.setenv("QZ_PILOT_WRAP_KEY", Fernet.generate_key().decode())
    with pytest.raises(HTTPException) as error:
        qz_connection_settings()
    assert error.value.status_code == 503


@pytest.mark.skipif(not os.getenv("QZ_TEST_FRESH_PG_URL"), reason="requires a fresh local pilot test database")
def test_concurrent_enrollment_restart_and_loss_in_fresh_postgres(monkeypatch):
    url = make_url(os.environ["QZ_TEST_FRESH_PG_URL"])
    assert url.host == "127.0.0.1" and url.database == url.username == "escalar_fiscal_piloto"
    db = create_engine(url)
    monkeypatch.setattr(pilot, "engine", db)
    for name, value in {
        "ENVIRONMENT": "production", "FISCAL_PILOT_ENABLED": "true", "DATABASE_URL": str(url),
        "FISCAL_LOCAL_ENABLED": "false", "FISCAL_PILOT_BUSINESS_ID": "1", "FISCAL_PILOT_BRANCH_ID": "1",
        "RENDER_SERVICE_ID": "srv-dc671aqjnfac73dshi3g", "POS_PUBLIC_BASE_URL": pilot.POS_ORIGIN,
        "QZ_PILOT_WRAP_KEY": Fernet.generate_key().decode(),
    }.items():
        monkeypatch.setenv(name, value)
    with db.begin() as conn:
        assert not inspect(conn).get_table_names() and not inspect(conn).has_schema("escalar_qz")
        conn.execute(text("CREATE TABLE alembic_version (version_num text)"))
        conn.execute(text("CREATE TABLE businesses (id int, slug text)"))
        conn.execute(text("CREATE TABLE branches (id int, business_id int, slug text)"))
        conn.execute(text("INSERT INTO businesses VALUES (1, 'escalar-fiscal-piloto')"))
        conn.execute(text("INSERT INTO branches VALUES (1, 1, 'principal')"))
    with pytest.raises(HTTPException):
        qz_connection_settings()
    with ThreadPoolExecutor(2) as pool:
        hashes = list(pool.map(lambda _: pilot.provision(), range(2)))
    assert hashes[0] == hashes[1]
    for _ in range(2):
        response = qz_connection_settings()
        assert response["mode"] == "signed"
        assert response["identity"]["fingerprint_sha256"] == hashes[0]
    with monkeypatch.context() as ctx:
        ctx.setenv("QZ_PILOT_WRAP_KEY", Fernet.generate_key().decode())
        with pytest.raises(HTTPException):
            qz_connection_settings()
    with db.begin() as conn:
        sealed = bytes(conn.scalar(text("SELECT encrypted_key FROM escalar_qz.identity")))
        assert b"PRIVATE KEY" not in sealed
        conn.execute(text("DELETE FROM escalar_qz.identity"))
    with pytest.raises(HTTPException):
        qz_connection_settings()
    with pytest.raises(NoResultFound):
        pilot.provision()
    with db.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM escalar_qz.identity")) == 0
    db.dispose()
