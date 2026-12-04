"""Remember an account's last POS branch within its business."""
import sqlalchemy as sa
from alembic import op

revision = "branch_preferences"
down_revision = "branch_fiscal_connections"
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    if not sa.inspect(conn).has_table("branch_preferences"):
        op.create_table("branch_preferences",
            sa.Column("auth_user_id", sa.String(120), primary_key=True),
            sa.Column("business_id", sa.Integer(), sa.ForeignKey("businesses.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("branch_id", sa.Integer(), sa.ForeignKey("branches.id", ondelete="CASCADE"), nullable=False))
    if conn.dialect.name == "postgresql":
        op.execute("ALTER TABLE branch_preferences ENABLE ROW LEVEL SECURITY")
        op.execute("REVOKE ALL ON branch_preferences FROM PUBLIC")
        roles = set(conn.execute(sa.text("SELECT rolname FROM pg_roles")).scalars())
        for role in ("anon", "authenticated"):
            if role in roles:
                op.execute(f"REVOKE ALL ON branch_preferences FROM {role}")
        if "escalar_pos_api" in roles:
            op.execute("GRANT SELECT, INSERT, UPDATE ON branch_preferences TO escalar_pos_api")
            op.execute("""DO $$ BEGIN
                IF NOT EXISTS (SELECT FROM pg_policy WHERE polrelid='branch_preferences'::regclass
                               AND polname='pos_api_server_access') THEN
                    CREATE POLICY pos_api_server_access ON branch_preferences TO escalar_pos_api
                        USING (true) WITH CHECK (true);
                END IF;
            END $$""")


def downgrade():
    op.drop_table("branch_preferences")
