"""Add private staff confirmations and an indexed, tenant-bound PIN fingerprint."""
from alembic import op
import sqlalchemy as sa

revision = "pos_staff_pin_email"
down_revision = "20261119_0030"
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    schema = sa.inspect(conn)
    if "pin_lookup" not in {c["name"] for c in schema.get_columns("staff_members")}:
        op.add_column("staff_members", sa.Column("pin_lookup", sa.String(64)))
    if "uq_staff_pin_lookup" not in {i["name"] for i in schema.get_indexes("staff_members")}:
        op.create_index("uq_staff_pin_lookup", "staff_members", ["business_id", "pin_lookup"], unique=True)
    if not schema.has_table("staff_email_confirmations"):
        op.create_table("staff_email_confirmations",
            sa.Column("staff_member_id", sa.Integer(), sa.ForeignKey("staff_members.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("email", sa.String(240), index=True, nullable=False),
            sa.Column("token_hash", sa.String(64), unique=True, nullable=False),
            sa.Column("code_hash", sa.String(64), nullable=False),
            sa.Column("code_lookup", sa.String(64), index=True, nullable=False),
            sa.Column("password_hash", sa.Text()),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("issued_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("attempts", sa.Integer(), nullable=False),
            sa.Column("delivery_status", sa.String(24), nullable=False))
    if not schema.has_table("staff_code_limits"):
        op.create_table("staff_code_limits",
            sa.Column("bucket", sa.Integer(), primary_key=True),
            sa.Column("window", sa.Integer(), nullable=False),
            sa.Column("count", sa.Integer(), nullable=False))
    if conn.dialect.name == "postgresql":
        roles = set(conn.execute(sa.text("SELECT rolname FROM pg_roles")).scalars())
        for table in ("staff_email_confirmations", "staff_code_limits"):
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"REVOKE ALL ON TABLE {table} FROM PUBLIC")
            for role in ("anon", "authenticated"):
                if role in roles:
                    op.execute(f"REVOKE ALL ON TABLE {table} FROM {role}")
            if "escalar_pos_api" in roles:
                op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {table} TO escalar_pos_api")
                op.execute(f"""DO $$ BEGIN
                    IF NOT EXISTS (SELECT FROM pg_policy WHERE polrelid='{table}'::regclass
                                   AND polname='pos_api_server_access') THEN
                        CREATE POLICY pos_api_server_access ON {table} FOR ALL TO escalar_pos_api
                            USING (true) WITH CHECK (true);
                    END IF;
                END $$""")
        if conn.scalar(sa.text("SELECT to_regclass('public.staff_code_limits_bucket_seq') IS NOT NULL")):
            op.execute("REVOKE ALL ON SEQUENCE public.staff_code_limits_bucket_seq FROM PUBLIC")
            for role in ("anon", "authenticated"):
                if role in roles:
                    op.execute(f"REVOKE ALL ON SEQUENCE public.staff_code_limits_bucket_seq FROM {role}")


def downgrade():
    op.drop_table("staff_code_limits")
    op.drop_table("staff_email_confirmations")
    op.drop_index("uq_staff_pin_lookup", table_name="staff_members")
    op.drop_column("staff_members", "pin_lookup")
