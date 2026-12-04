"""Keep POS menu removal distinct from temporary unavailability."""
from alembic import op
import sqlalchemy as sa

revision = "pos_product_archive"
down_revision = "branch_preferences"
branch_labels = None
depends_on = None


def upgrade():
    if "archived_at" not in {col["name"] for col in sa.inspect(op.get_bind()).get_columns("products")}:
        op.add_column("products", sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    if op.get_bind().execute(sa.text("SELECT 1 FROM products WHERE archived_at IS NOT NULL LIMIT 1")).first():
        raise RuntimeError("Preserve archived menu products when rolling back the application")
    op.drop_column("products", "archived_at")
