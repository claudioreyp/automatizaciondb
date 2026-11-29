"""Database and tenant identity of the isolated fiscal pilot."""
from sqlalchemy import inspect, select, text

from ..models import Branch, Business

DATABASE = "escalar_fiscal_piloto"
BUSINESS_SLUG = "escalar-fiscal-piloto"
BRANCH_SLUG = "principal"
POS_ORIGIN = "https://escalar-fiscal-piloto.vercel.app"


def check_database(connection):
    url = connection.engine.url
    if url.get_backend_name() != "postgresql" or (url.database, url.username) != (DATABASE, DATABASE):
        raise RuntimeError("PILOT_DATABASE_MISMATCH")
    if tuple(connection.execute(text("SELECT current_database(), session_user")).one()) != (DATABASE, DATABASE):
        raise RuntimeError("PILOT_DATABASE_MISMATCH")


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
