"""Allow a branch to use the verified production credential of its business."""
from alembic import op
import sqlalchemy as sa

revision = "branch_fiscal_connections"
down_revision = "fiscal_commercial_links"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("fiscal_issuers") as table:
        table.add_column(sa.Column("establishment_code", sa.String(4), nullable=False, server_default="0000"))
        table.add_column(sa.Column("shared_issuer_id", sa.Integer(), nullable=True))
        table.create_foreign_key("fk_fiscal_shared_issuer", "fiscal_issuers", ["shared_issuer_id"], ["id"])


def downgrade():
    if op.get_bind().execute(sa.text(
        "SELECT 1 FROM fiscal_issuers WHERE shared_issuer_id IS NOT NULL OR establishment_code <> '0000' LIMIT 1"
    )).first():
        raise RuntimeError("Preserve branch fiscal connections when rolling back the application")
    with op.batch_alter_table("fiscal_issuers") as table:
        table.drop_constraint("fk_fiscal_shared_issuer", type_="foreignkey")
        table.drop_column("shared_issuer_id")
        table.drop_column("establishment_code")
