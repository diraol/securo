"""Dated statement checkpoints and reviewed movements (#2278).

Revision ID: 180
Revises: 179
"""

import sqlalchemy as sa
from alembic import op

revision = "180"
down_revision = "179"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "statement_checkpoints",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("account_id", sa.Uuid(), sa.ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("cutoff", sa.Date(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("closing", sa.Numeric(15, 2), nullable=False),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.UniqueConstraint("workspace_id", "account_id", "cutoff", "revision",
                            name="uq_statement_checkpoint_revision"),
    )
    op.create_index("ix_statement_checkpoints_account_id", "statement_checkpoints", ["account_id"])


def downgrade() -> None:
    op.drop_table("statement_checkpoints")
