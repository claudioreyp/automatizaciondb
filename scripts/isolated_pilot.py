"""Migrate or serve the dedicated Render instance for the Escalar fiscal pilot."""
import argparse
import json
import os
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, select, text
from sqlalchemy.orm import Session

from app.database import engine
from app.fiscal.config import FiscalSettings
from app.fiscal.schemas import SeriesInput
from app.fiscal.security import production_credentials
from app.fiscal.transport import ApiSunatClient
from app.models import Branch, Business
from scripts.enroll_fiscal_pilot import Enrollment, checked_numbering, enroll, safe_error_code


DATABASE = "escalar_fiscal_piloto"
BUSINESS_SLUG = "escalar-fiscal-piloto"
BRANCH_SLUG = "principal"
PROFILE_FILE = Path("/etc/secrets/perfil-piloto.json")


def check_scope(connection, *, allow_empty):
    tables = set(inspect(connection).get_table_names())
    if not tables and allow_empty:
        return
    if not {"businesses", "branches", "alembic_version"}.issubset(tables):
        raise RuntimeError("PILOT_SCHEMA_UNRECOGNIZED")
    businesses = list(connection.execute(select(Business.id, Business.slug)))
    branches = list(connection.execute(select(Branch.id, Branch.business_id, Branch.slug)))
    if businesses != [(1, BUSINESS_SLUG)] or branches != [(1, 1, BRANCH_SLUG)]:
        raise RuntimeError("PILOT_TENANT_MISMATCH")


def fiscal_setup(db, settings):
    series = os.getenv("FISCAL_PILOT_VERIFY_SERIES", "").strip()
    if series.lower() == "off":
        series = ""
    if not series and not PROFILE_FILE.exists():
        return None
    if settings.production_scope != (1, 1) or settings.production_issuance_enabled:
        raise ValueError("PILOT_SCOPE_OR_PAUSE_REQUIRED")
    if series:
        names = [part.strip() for part in series.split(",")]
        if len(names) != 2:
            raise ValueError("PILOT_REQUIRES_INVOICE_AND_RECEIPT_SERIES")
        items = [SeriesInput(document_type=kind, series=name) for kind, name in zip(("01", "03"), names)]
        provider = ApiSunatClient(production_credentials(os.getenv("FISCAL_PILOT_PERSONA_ID")), settings=settings)
        evidence = []
        for item in items:
            last, suggested = checked_numbering(provider, item)
            evidence.append({"series": item.series, "lastNumber": last, "suggestedNumber": suggested})
        return json.dumps({"environment": "production", "numbering": evidence}, separators=(",", ":"))
    enrollment = Enrollment.model_validate_json(PROFILE_FILE.read_bytes())
    provider = ApiSunatClient(production_credentials(enrollment.persona_id), settings=settings)
    return enroll(db, enrollment, settings, provider, apply=True)


def prepare(*, migrate):
    settings = FiscalSettings.from_env()
    if settings.production_scope != (1, 1) or (migrate and settings.production_issuance_enabled):
        raise RuntimeError("PILOT_SCOPE_OR_PAUSE_REQUIRED")
    if engine.url.database != DATABASE or engine.url.username != DATABASE:
        raise RuntimeError("PILOT_DATABASE_MISMATCH")
    result = None
    with engine.begin() as connection:
        if tuple(connection.execute(text("SELECT current_database(), session_user")).one()) != (DATABASE, DATABASE):
            raise RuntimeError("PILOT_DATABASE_MISMATCH")
        if migrate:
            connection.execute(text("SELECT pg_advisory_xact_lock(20615906523)"))
        check_scope(connection, allow_empty=migrate)
        if migrate:
            fresh = not inspect(connection).has_table("businesses")
            config = Config("alembic.ini")
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
            if fresh:
                with Session(bind=connection) as session:
                    business = Business(slug=BUSINESS_SLUG, name="ESCALARAI S.A.C.")
                    session.add(business)
                    session.flush()
                    session.add(Branch(business_id=business.id, slug=BRANCH_SLUG, name="Escalar · Piloto fiscal"))
                    session.flush()
                    session.commit()
            check_scope(connection, allow_empty=False)
            with Session(bind=connection) as session:
                result = fiscal_setup(session, settings)
                session.commit()
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["migrate", "serve"])
    action = parser.parse_args().action
    try:
        result = prepare(migrate=action == "migrate")
    except Exception as exc:
        parser.exit(1, f"PILOT_PREPARATION_FAILED [{safe_error_code(exc)}]\n")
    if result is not None:
        print(result)
    if action == "serve":
        import uvicorn

        uvicorn.run("main:app", host="0.0.0.0", port=int(os.environ["PORT"]),
                    access_log=False, log_config="logging.json")
