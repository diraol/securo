"""Invalidate transaction detail validators across ledger restores.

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
    op.add_column(
        "workspaces",
        sa.Column("restore_generation", sa.BigInteger(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("workspaces", "restore_generation")
