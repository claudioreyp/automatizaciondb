"""Scope staff to cash registers and route table checks to their selected register."""
import sqlalchemy as sa
from alembic import op

revision = "pos_staff_registers"
down_revision = "pos_staff_pin_email"
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    schema = sa.inspect(conn)
    if not schema.has_table("staff_member_cash_registers"):
        op.create_table("staff_member_cash_registers",
            sa.Column("staff_member_id", sa.Integer(), sa.ForeignKey("staff_members.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("register_id", sa.Integer(), sa.ForeignKey("cash_registers.id", ondelete="CASCADE"), primary_key=True))
    # Preserve the existing branch register access of cashiers and waiters on upgrade.
    op.execute("""INSERT INTO staff_member_cash_registers (staff_member_id, register_id)
        SELECT DISTINCT sb.staff_member_id, cr.id FROM staff_member_branches sb
        JOIN staff_member_roles sr ON sr.staff_member_id = sb.staff_member_id AND sr.business_id = sb.business_id
        JOIN cash_registers cr ON cr.branch_id = sb.branch_id AND cr.business_id = sb.business_id
        WHERE sr.role IN ('cashier', 'waiter') AND cr.active AND cr.archived_at IS NULL
        AND NOT EXISTS (SELECT 1 FROM staff_member_cash_registers existing
            WHERE existing.staff_member_id = sb.staff_member_id)""")
    if "checkout_register_id" not in {c["name"] for c in schema.get_columns("orders")}:
        if conn.dialect.name == "sqlite":
            op.execute("ALTER TABLE orders ADD COLUMN checkout_register_id INTEGER REFERENCES cash_registers(id) ON DELETE SET NULL")
        else:
            op.add_column("orders", sa.Column("checkout_register_id", sa.Integer(),
                sa.ForeignKey("cash_registers.id", ondelete="SET NULL")))
    if "ix_orders_checkout_register_id" not in {i["name"] for i in schema.get_indexes("orders")}:
        op.create_index("ix_orders_checkout_register_id", "orders", ["checkout_register_id"])
    if conn.dialect.name == "postgresql":
        op.execute("ALTER TABLE staff_member_cash_registers ENABLE ROW LEVEL SECURITY")
        op.execute("REVOKE ALL ON staff_member_cash_registers FROM PUBLIC")
        roles = set(conn.execute(sa.text("SELECT rolname FROM pg_roles")).scalars())
        for role in ("anon", "authenticated"):
            if role in roles:
                op.execute(f"REVOKE ALL ON staff_member_cash_registers FROM {role}")
        if "escalar_pos_api" in roles:
            op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON staff_member_cash_registers TO escalar_pos_api")
            op.execute("""DO $$ BEGIN
                IF NOT EXISTS (SELECT FROM pg_policy WHERE polrelid='staff_member_cash_registers'::regclass
                               AND polname='pos_api_server_access') THEN
                    CREATE POLICY pos_api_server_access ON staff_member_cash_registers FOR ALL TO escalar_pos_api
                        USING (true) WITH CHECK (true);
                END IF;
            END $$""")


def downgrade():
    op.drop_index("ix_orders_checkout_register_id", table_name="orders")
    with op.batch_alter_table("orders") as batch:
        batch.drop_column("checkout_register_id")
    op.drop_table("staff_member_cash_registers")
