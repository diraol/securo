"""Short-lived receipts for single transaction creation."""
import sqlalchemy as sa
from alembic import op

revision = "177"
down_revision = "176"


def upgrade() -> None:
    op.create_table(
        "transaction_create_receipts",
        sa.Column("workspace_id", sa.UUID(), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("key_digest", sa.String(64), primary_key=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("transaction_id", sa.UUID(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False, index=True),
    )


def downgrade() -> None:
    op.drop_table("transaction_create_receipts")
