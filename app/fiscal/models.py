"""Additive fiscal ledger; financial/order records remain owned by the POS."""
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, ForeignKeyConstraint, Index, Integer, LargeBinary, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..database import Base
from ..models import TimestampMixin, utcnow


def uid() -> str:
    return str(uuid4())


class FiscalSalesGrant(Base):
    __tablename__ = "fiscal_sales_grants"
    __table_args__ = (ForeignKeyConstraint(
        ["staff_member_id", "branch_id"], ["staff_member_branches.staff_member_id", "staff_member_branches.branch_id"],
        ondelete="CASCADE"),)
    staff_member_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    branch_id: Mapped[int] = mapped_column(Integer, primary_key=True)


class FiscalIssuer(Base, TimestampMixin):
    __tablename__ = "fiscal_issuers"
    __table_args__ = (UniqueConstraint("business_id", "branch_id", name="uq_fiscal_issuer_scope"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    branch_id: Mapped[int] = mapped_column(ForeignKey("branches.id"), index=True)
    environment: Mapped[str] = mapped_column(String(20), default="mock")
    ruc: Mapped[str] = mapped_column(String(11))
    legal_name: Mapped[str] = mapped_column(String(180))
    address: Mapped[str] = mapped_column(String(300))
    establishment_code: Mapped[str] = mapped_column(String(4), default="0000", server_default="0000")
    ubigeo: Mapped[str] = mapped_column(String(6))
    currency: Mapped[str] = mapped_column(String(3), default="PEN")
    tax_regime: Mapped[str] = mapped_column(String(20))
    provider_persona_id: Mapped[str | None] = mapped_column(String(100))
    provider_token_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    provider_link_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    shared_issuer_id: Mapped[int | None] = mapped_column(ForeignKey("fiscal_issuers.id"))
    shared_issuer: Mapped["FiscalIssuer | None"] = relationship(remote_side=[id], foreign_keys=[shared_issuer_id])
    development_persona_id: Mapped[str | None] = mapped_column(String(100))
    development_token_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    development_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verification_note: Mapped[str] = mapped_column(Text)
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    default_affectation: Mapped[str] = mapped_column(String(2), default="10")
    default_tax_rate: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("18"))
    reduced_rate_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    tax_profiles: Mapped[dict] = mapped_column(JSON, default=dict)
    version: Mapped[int] = mapped_column(Integer, default=1)

    @property
    def business_regime_changed(self) -> bool:
        return bool(self.shared_issuer_id and self.shared_issuer and self.shared_issuer.tax_regime != self.tax_regime)


class FiscalTaxProfile(Base):
    __tablename__ = "fiscal_tax_profiles"
    __table_args__ = (UniqueConstraint("issuer_id", "revision", name="uq_fiscal_tax_revision"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    issuer_id: Mapped[int] = mapped_column(ForeignKey("fiscal_issuers.id"), index=True)
    revision: Mapped[int] = mapped_column(Integer)
    snapshot: Mapped[dict] = mapped_column(JSON)
    verified_by: Mapped[str] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class FiscalSeries(Base):
    __tablename__ = "fiscal_series"
    __table_args__ = (UniqueConstraint("environment", "ruc", "document_type", "series", name="uq_fiscal_series"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    issuer_id: Mapped[int] = mapped_column(ForeignKey("fiscal_issuers.id"), index=True)
    environment: Mapped[str] = mapped_column(String(20))
    ruc: Mapped[str] = mapped_column(String(11))
    document_type: Mapped[str] = mapped_column(String(2))
    series: Mapped[str] = mapped_column(String(4))
    last_number: Mapped[int] = mapped_column(Integer, default=0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class FiscalDocument(Base, TimestampMixin):
    __tablename__ = "fiscal_documents"
    __table_args__ = (
        UniqueConstraint("environment", "ruc", "document_type", "series", "number", name="uq_fiscal_document_number"),
        UniqueConstraint("business_id", "branch_id", "idempotency_key", name="uq_fiscal_document_idempotency"),
        UniqueConstraint("environment", "primary_order_id", name="uq_fiscal_primary_order"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"), index=True)
    branch_id: Mapped[int] = mapped_column(ForeignKey("branches.id"), index=True)
    issuer_id: Mapped[int] = mapped_column(ForeignKey("fiscal_issuers.id"), index=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    primary_order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"))
    environment: Mapped[str] = mapped_column(String(20))
    ruc: Mapped[str] = mapped_column(String(11))
    document_type: Mapped[str] = mapped_column(String(2))
    series: Mapped[str] = mapped_column(String(4))
    number: Mapped[int] = mapped_column(Integer)
    file_name: Mapped[str] = mapped_column(String(80))
    local_status: Mapped[str] = mapped_column(String(30), default="queued", index=True)
    provider_status: Mapped[str | None] = mapped_column(String(30))
    provider_document_id: Mapped[str | None] = mapped_column(String(100))
    snapshot: Mapped[dict] = mapped_column(JSON)
    preview_hash: Mapped[str] = mapped_column(String(64))
    request_fingerprint: Mapped[str] = mapped_column(String(64))
    idempotency_key: Mapped[str] = mapped_column(String(120))
    original_document_id: Mapped[str | None] = mapped_column(ForeignKey("fiscal_documents.id"), index=True)
    created_by: Mapped[str] = mapped_column(String(120))
    issue_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    response_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    faults: Mapped[list] = mapped_column(JSON, default=list)
    notes: Mapped[list] = mapped_column(JSON, default=list)
    version: Mapped[int] = mapped_column(Integer, default=1)


class FiscalConcept(Base):
    __tablename__ = "fiscal_concepts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    document_id: Mapped[str] = mapped_column(ForeignKey("fiscal_documents.id"), index=True)
    order_item_id: Mapped[int | None] = mapped_column(ForeignKey("order_items.id"))
    snapshot: Mapped[dict] = mapped_column(JSON)


class FiscalJob(Base, TimestampMixin):
    __tablename__ = "fiscal_jobs"
    __table_args__ = (Index("ix_fiscal_jobs_available", "status", "available_at"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    document_id: Mapped[str] = mapped_column(ForeignKey("fiscal_documents.id"), unique=True)
    kind: Mapped[str] = mapped_column(String(20), default="send")
    status: Mapped[str] = mapped_column(String(30), default="queued")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    lease_hash: Mapped[str | None] = mapped_column(String(64))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fencing_version: Mapped[int] = mapped_column(Integer, default=0)
    last_error_code: Mapped[str | None] = mapped_column(String(80))


class FiscalAttempt(Base):
    __tablename__ = "fiscal_attempts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    document_id: Mapped[str] = mapped_column(ForeignKey("fiscal_documents.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20))
    attempt_number: Mapped[int] = mapped_column(Integer)
    request: Mapped[dict] = mapped_column(JSON, default=dict)
    response: Mapped[dict] = mapped_column(JSON, default=dict)
    error_code: Mapped[str | None] = mapped_column(String(80))
    outcome: Mapped[str] = mapped_column(String(30), default="started")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class FiscalEvent(Base):
    __tablename__ = "fiscal_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    document_id: Mapped[str] = mapped_column(ForeignKey("fiscal_documents.id"), index=True)
    event: Mapped[str] = mapped_column(String(80))
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    actor_id: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class FiscalArtifact(Base):
    __tablename__ = "fiscal_artifacts"
    __table_args__ = (UniqueConstraint("document_id", "kind", "format", name="uq_fiscal_artifact"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    document_id: Mapped[str] = mapped_column(ForeignKey("fiscal_documents.id"), index=True)
    kind: Mapped[str] = mapped_column(String(10))
    format: Mapped[str] = mapped_column(String(20), default="")
    content: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    storage_path: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(String(64))
    byte_size: Mapped[int] = mapped_column(Integer)
    media_type: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
