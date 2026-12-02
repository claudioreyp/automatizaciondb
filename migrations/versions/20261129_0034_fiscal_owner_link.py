"""Store a verified owner's encrypted provider credential on the enrolled issuer."""
from alembic import op
import sqlalchemy as sa

revision = "fiscal_owner_link"
down_revision = "fiscal_pilot_ledger"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("fiscal_issuers", sa.Column("provider_token_ciphertext", sa.LargeBinary(), nullable=True))
    op.add_column("fiscal_issuers", sa.Column("provider_link_checked_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_column("fiscal_issuers", "provider_link_checked_at")
    op.drop_column("fiscal_issuers", "provider_token_ciphertext")
