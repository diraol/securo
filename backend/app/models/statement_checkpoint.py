import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import JSON, Date, DateTime, ForeignKey, Integer, Numeric, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class StatementCheckpoint(Base):
    """A reviewed closing. Only the highest revision for a cutoff is active."""

    __tablename__ = "statement_checkpoints"
    __table_args__ = (
        UniqueConstraint("workspace_id", "account_id", "cutoff", "revision",
                         name="uq_statement_checkpoint_revision"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE")
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    cutoff: Mapped[date] = mapped_column(Date)
    revision: Mapped[int] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(3))
    closing: Mapped[Decimal] = mapped_column(Numeric(15, 2))
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"))
    reviewed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
    # A snapshot, not a foreign key. Deleting a movement must preserve the
    # amount, day and identity the reviewer saw, including the opening row.
    evidence: Mapped[list[dict]] = mapped_column(JSON)
