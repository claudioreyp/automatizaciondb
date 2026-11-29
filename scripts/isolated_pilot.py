"""Prepare and serve the dedicated Render instance for the Escalar fiscal pilot."""
import argparse
import json
import os
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from app.database import engine
from app.fiscal.config import FiscalSettings
from app.fiscal.pilot_scope import BRANCH_SLUG, BUSINESS_SLUG, DATABASE, check_database, check_scope
from app.fiscal.schemas import SeriesInput
from app.fiscal.security import production_credentials
from app.fiscal.transport import ApiSunatClient
from app.models import Branch, Business
from scripts.enroll_fiscal_pilot import Enrollment, checked_numbering, enroll, safe_error_code


PROFILE_FILE = Path("/etc/secrets/perfil-piloto.json")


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
        if not migrate:
            connection.execute(text("SET TRANSACTION READ ONLY"))
        check_database(connection)
        if migrate:
            connection.execute(text("SELECT pg_advisory_xact_lock(20615906523)"))
        check_scope(connection, allow_empty=migrate)
        config = Config("alembic.ini")
        if migrate:
            fresh = not inspect(connection).has_table("businesses")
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
        else:
            head = ScriptDirectory.from_config(config).get_current_head()
            revisions = connection.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
            if not head or revisions != [head]:
                raise RuntimeError("PILOT_SCHEMA_UPGRADE_REQUIRED")
    return result


def predeploy():
    return prepare(migrate=not FiscalSettings.from_env().production_issuance_enabled)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["predeploy", "migrate", "serve"])
    action = parser.parse_args().action
    try:
        result = predeploy() if action == "predeploy" else prepare(migrate=action == "migrate")
    except Exception as exc:
        parser.exit(1, f"PILOT_PREPARATION_FAILED [{safe_error_code(exc)}]\n")
    if result is not None:
        print(result)
    if action == "serve":
        import uvicorn

        uvicorn.run("main:app", host="0.0.0.0", port=int(os.environ["PORT"]),
                    access_log=False, log_config="logging.json")
