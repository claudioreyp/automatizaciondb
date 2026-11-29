"""Initial multi-tenant restaurant POS schema.

Revision ID: 20260717_0001
Revises:
"""

from alembic import op

from app.database import Base
from app import models  # noqa: F401


revision = "20260717_0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The fiscal ledger has its own additive migration, privileges and policies.
    legacy_tables = [table for table in Base.metadata.sorted_tables if not table.name.startswith("fiscal_")]
    Base.metadata.create_all(bind=op.get_bind(), tables=legacy_tables, checkfirst=True)


def downgrade() -> None:
    Base.metadata.drop_all(bind=op.get_bind(), checkfirst=True)
