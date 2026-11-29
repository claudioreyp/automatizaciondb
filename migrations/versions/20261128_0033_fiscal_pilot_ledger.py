"""Add isolated fiscal ledger; no existing POS tables or records are modified."""
from alembic import op
import sqlalchemy as sa

revision = "fiscal_pilot_ledger"
down_revision = "pos_staff_registers"
branch_labels = None
depends_on = None

TABLES = ('fiscal_issuers', 'fiscal_tax_profiles', 'fiscal_series', 'fiscal_documents', 'fiscal_concepts', 'fiscal_jobs', 'fiscal_attempts', 'fiscal_events', 'fiscal_artifacts', 'fiscal_sales_grants')


def upgrade():
    op.create_table('fiscal_issuers',
        sa.Column('id', sa.Integer(), nullable=False, primary_key=True),
        sa.Column('business_id', sa.Integer(), sa.ForeignKey('businesses.id'), nullable=False),
        sa.Column('branch_id', sa.Integer(), sa.ForeignKey('branches.id'), nullable=False),
        sa.Column('environment', sa.String(20), nullable=False),
        sa.Column('ruc', sa.String(11), nullable=False),
        sa.Column('legal_name', sa.String(180), nullable=False),
        sa.Column('address', sa.String(300), nullable=False),
        sa.Column('ubigeo', sa.String(6), nullable=False),
        sa.Column('currency', sa.String(3), nullable=False),
        sa.Column('tax_regime', sa.String(20), nullable=False),
        sa.Column('verification_note', sa.Text(), nullable=False),
        sa.Column('provider_persona_id', sa.String(100), nullable=True),
        sa.Column('verified_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('default_affectation', sa.String(2), nullable=False),
        sa.Column('default_tax_rate', sa.Numeric(5, 2), nullable=False),
        sa.Column('reduced_rate_verified', sa.Boolean(), nullable=False),
        sa.Column('tax_profiles', sa.JSON(), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint('business_id', 'branch_id', name='uq_fiscal_issuer_scope'),
    )
    op.create_index('ix_fiscal_issuers_branch_id', 'fiscal_issuers', ['branch_id'], unique=False)
    op.create_index('ix_fiscal_issuers_business_id', 'fiscal_issuers', ['business_id'], unique=False)
    op.create_table('fiscal_tax_profiles',
        sa.Column('id', sa.Integer(), nullable=False, primary_key=True),
        sa.Column('issuer_id', sa.Integer(), sa.ForeignKey('fiscal_issuers.id'), nullable=False),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('snapshot', sa.JSON(), nullable=False),
        sa.Column('verified_by', sa.String(120), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint('issuer_id', 'revision', name='uq_fiscal_tax_revision'),
    )
    op.create_index('ix_fiscal_tax_profiles_issuer_id', 'fiscal_tax_profiles', ['issuer_id'], unique=False)
    op.create_table('fiscal_series',
        sa.Column('id', sa.Integer(), nullable=False, primary_key=True),
        sa.Column('issuer_id', sa.Integer(), sa.ForeignKey('fiscal_issuers.id'), nullable=False),
        sa.Column('environment', sa.String(20), nullable=False),
        sa.Column('ruc', sa.String(11), nullable=False),
        sa.Column('document_type', sa.String(2), nullable=False),
        sa.Column('series', sa.String(4), nullable=False),
        sa.Column('last_number', sa.Integer(), nullable=False),
        sa.Column('enabled', sa.Boolean(), nullable=False),
        sa.UniqueConstraint('environment', 'ruc', 'document_type', 'series', name='uq_fiscal_series'),
    )
    op.create_index('ix_fiscal_series_issuer_id', 'fiscal_series', ['issuer_id'], unique=False)
    op.create_table('fiscal_documents',
        sa.Column('id', sa.String(36), nullable=False, primary_key=True),
        sa.Column('business_id', sa.Integer(), sa.ForeignKey('businesses.id'), nullable=False),
        sa.Column('branch_id', sa.Integer(), sa.ForeignKey('branches.id'), nullable=False),
        sa.Column('issuer_id', sa.Integer(), sa.ForeignKey('fiscal_issuers.id'), nullable=False),
        sa.Column('order_id', sa.Integer(), sa.ForeignKey('orders.id'), nullable=False),
        sa.Column('primary_order_id', sa.Integer(), sa.ForeignKey('orders.id'), nullable=True),
        sa.Column('environment', sa.String(20), nullable=False),
        sa.Column('ruc', sa.String(11), nullable=False),
        sa.Column('document_type', sa.String(2), nullable=False),
        sa.Column('series', sa.String(4), nullable=False),
        sa.Column('number', sa.Integer(), nullable=False),
        sa.Column('file_name', sa.String(80), nullable=False),
        sa.Column('local_status', sa.String(30), nullable=False),
        sa.Column('provider_status', sa.String(30), nullable=True),
        sa.Column('provider_document_id', sa.String(100), nullable=True),
        sa.Column('snapshot', sa.JSON(), nullable=False),
        sa.Column('preview_hash', sa.String(64), nullable=False),
        sa.Column('request_fingerprint', sa.String(64), nullable=False),
        sa.Column('idempotency_key', sa.String(120), nullable=False),
        sa.Column('original_document_id', sa.String(36), sa.ForeignKey('fiscal_documents.id'), nullable=True),
        sa.Column('created_by', sa.String(120), nullable=False),
        sa.Column('issue_time', sa.DateTime(timezone=True), nullable=True),
        sa.Column('response_time', sa.DateTime(timezone=True), nullable=True),
        sa.Column('faults', sa.JSON(), nullable=False),
        sa.Column('notes', sa.JSON(), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint('business_id', 'branch_id', 'idempotency_key', name='uq_fiscal_document_idempotency'),
        sa.UniqueConstraint('environment', 'primary_order_id', name='uq_fiscal_primary_order'),
        sa.UniqueConstraint('environment', 'ruc', 'document_type', 'series', 'number', name='uq_fiscal_document_number'),
    )
    op.create_index('ix_fiscal_documents_branch_id', 'fiscal_documents', ['branch_id'], unique=False)
    op.create_index('ix_fiscal_documents_business_id', 'fiscal_documents', ['business_id'], unique=False)
    op.create_index('ix_fiscal_documents_issuer_id', 'fiscal_documents', ['issuer_id'], unique=False)
    op.create_index('ix_fiscal_documents_local_status', 'fiscal_documents', ['local_status'], unique=False)
    op.create_index('ix_fiscal_documents_order_id', 'fiscal_documents', ['order_id'], unique=False)
    op.create_index('ix_fiscal_documents_original_document_id', 'fiscal_documents', ['original_document_id'], unique=False)
    op.create_table('fiscal_concepts',
        sa.Column('id', sa.Integer(), nullable=False, primary_key=True),
        sa.Column('document_id', sa.String(36), sa.ForeignKey('fiscal_documents.id'), nullable=False),
        sa.Column('order_item_id', sa.Integer(), sa.ForeignKey('order_items.id'), nullable=True),
        sa.Column('snapshot', sa.JSON(), nullable=False),
    )
    op.create_index('ix_fiscal_concepts_document_id', 'fiscal_concepts', ['document_id'], unique=False)
    op.create_table('fiscal_jobs',
        sa.Column('id', sa.String(36), nullable=False, primary_key=True),
        sa.Column('document_id', sa.String(36), sa.ForeignKey('fiscal_documents.id'), nullable=False),
        sa.Column('kind', sa.String(20), nullable=False),
        sa.Column('status', sa.String(30), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('available_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('lease_hash', sa.String(64), nullable=True),
        sa.Column('lease_until', sa.DateTime(timezone=True), nullable=True),
        sa.Column('fencing_version', sa.Integer(), nullable=False),
        sa.Column('last_error_code', sa.String(80), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint('document_id', name=None),
    )
    op.create_index('ix_fiscal_jobs_available', 'fiscal_jobs', ['status', 'available_at'], unique=False)
    op.create_table('fiscal_attempts',
        sa.Column('id', sa.String(36), nullable=False, primary_key=True),
        sa.Column('document_id', sa.String(36), sa.ForeignKey('fiscal_documents.id'), nullable=False),
        sa.Column('kind', sa.String(20), nullable=False),
        sa.Column('attempt_number', sa.Integer(), nullable=False),
        sa.Column('request', sa.JSON(), nullable=False),
        sa.Column('response', sa.JSON(), nullable=False),
        sa.Column('error_code', sa.String(80), nullable=True),
        sa.Column('outcome', sa.String(30), nullable=False),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index('ix_fiscal_attempts_document_id', 'fiscal_attempts', ['document_id'], unique=False)
    op.create_table('fiscal_events',
        sa.Column('id', sa.Integer(), nullable=False, primary_key=True),
        sa.Column('document_id', sa.String(36), sa.ForeignKey('fiscal_documents.id'), nullable=False),
        sa.Column('event', sa.String(80), nullable=False),
        sa.Column('payload', sa.JSON(), nullable=False),
        sa.Column('actor_id', sa.String(120), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index('ix_fiscal_events_document_id', 'fiscal_events', ['document_id'], unique=False)
    op.create_table('fiscal_artifacts',
        sa.Column('id', sa.String(36), nullable=False, primary_key=True),
        sa.Column('document_id', sa.String(36), sa.ForeignKey('fiscal_documents.id'), nullable=False),
        sa.Column('kind', sa.String(10), nullable=False),
        sa.Column('format', sa.String(20), nullable=False),
        sa.Column('storage_path', sa.Text(), nullable=False),
        sa.Column('content', sa.LargeBinary(), nullable=True),
        sa.Column('sha256', sa.String(64), nullable=False),
        sa.Column('byte_size', sa.Integer(), nullable=False),
        sa.Column('media_type', sa.String(100), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint('document_id', 'kind', 'format', name='uq_fiscal_artifact'),
    )
    op.create_index('ix_fiscal_artifacts_document_id', 'fiscal_artifacts', ['document_id'], unique=False)
    op.create_table("fiscal_sales_grants",
        sa.Column("staff_member_id", sa.Integer(), nullable=False),
        sa.Column("branch_id", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("staff_member_id", "branch_id"),
        sa.ForeignKeyConstraint(["staff_member_id", "branch_id"],
            ["staff_member_branches.staff_member_id", "staff_member_branches.branch_id"], ondelete="CASCADE"))
    if op.get_bind().dialect.name == "postgresql":
        for table in TABLES:
            op.execute(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')
            op.execute(f'REVOKE ALL ON TABLE "{table}" FROM PUBLIC')
            # Keep optional Supabase role checks on the server so offline SQL is identical.
            # The only serial sequences are the five integer identity keys.
            serial = table in {"fiscal_issuers", "fiscal_tax_profiles", "fiscal_series", "fiscal_concepts", "fiscal_events"}
            sequence = f"{table}_id_seq"
            revoke_sequence = f"""EXECUTE 'REVOKE ALL ON SEQUENCE "{sequence}" FROM ' || quote_ident(role_name);""" if serial else ""
            if serial:
                op.execute(f'REVOKE ALL ON SEQUENCE "{sequence}" FROM PUBLIC')
            op.execute(f"""DO $$ DECLARE role_name text;
                BEGIN
                    FOR role_name IN SELECT rolname FROM pg_roles
                        WHERE rolname IN ('anon', 'authenticated', 'service_role')
                    LOOP
                        EXECUTE 'REVOKE ALL ON TABLE "{table}" FROM ' || quote_ident(role_name);
                        {revoke_sequence}
                    END LOOP;
                    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='escalar_pos_api') THEN
                        GRANT SELECT, INSERT, UPDATE ON TABLE "{table}" TO escalar_pos_api;
                        {'GRANT DELETE ON TABLE "fiscal_sales_grants" TO escalar_pos_api;' if table == "fiscal_sales_grants" else ""}
                        {f'GRANT USAGE ON SEQUENCE "{sequence}" TO escalar_pos_api;' if serial else ""}
                        CREATE POLICY pos_api_server_access ON "{table}" FOR ALL TO escalar_pos_api
                            USING (true) WITH CHECK (true);
                    END IF;
                END $$;""")


def downgrade():
    connection = op.get_bind()
    for table in TABLES:
        if connection.execute(sa.text(f'SELECT 1 FROM "{table}" LIMIT 1')).first():
            raise RuntimeError("Fiscal records must be preserved; disable the module instead of dropping its ledger")
    for table in reversed(TABLES):
        op.drop_table(table)
