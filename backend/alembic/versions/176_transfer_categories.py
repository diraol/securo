"""Workspace transfer category policy and per-leg undo.

Revision ID: 176
Revises: 175
"""

import sqlalchemy as sa

from alembic import op

revision = "176"
down_revision = "175"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "workspaces",
        sa.Column("transfer_category_mode", sa.String(20), nullable=False, server_default="disabled"),
    )
    op.add_column("workspaces", sa.Column("transfer_category_id", sa.Uuid()))
    op.add_column(
        "workspaces",
        sa.Column("transfer_category_missing", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    for name in ("pair", "previous", "assigned"):
        op.add_column("transactions", sa.Column(f"transfer_category_{name}_id", sa.Uuid()))


def downgrade() -> None:
    for name in ("pair", "previous", "assigned"):
        op.drop_column("transactions", f"transfer_category_{name}_id")
    op.drop_column("workspaces", "transfer_category_missing")
    op.drop_column("workspaces", "transfer_category_id")
    op.drop_column("workspaces", "transfer_category_mode")
