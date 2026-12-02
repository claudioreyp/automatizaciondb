"""Store independently verified Development credentials on the branch's fiscal profile."""
from alembic import op
import sqlalchemy as sa

revision = "fiscal_commercial_links"
down_revision = "fiscal_owner_link"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("fiscal_issuers", sa.Column("development_persona_id", sa.String(100)))
    op.add_column("fiscal_issuers", sa.Column("development_token_ciphertext", sa.LargeBinary()))
    op.add_column("fiscal_issuers", sa.Column("development_checked_at", sa.DateTime(timezone=True)))


def downgrade():
    if op.get_bind().execute(sa.text(
        "SELECT 1 FROM fiscal_issuers WHERE development_persona_id IS NOT NULL LIMIT 1"
    )).first():
        raise RuntimeError("Preserve existing fiscal links when rolling back the application")
    op.drop_column("fiscal_issuers", "development_checked_at")
    op.drop_column("fiscal_issuers", "development_token_ciphertext")
    op.drop_column("fiscal_issuers", "development_persona_id")
