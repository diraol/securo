"""Track omitted openings and statement opening provenance.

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
    # Existing zero balances have no reliable provenance.
    op.add_column("accounts", sa.Column("opening_unset", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column("import_logs", sa.Column("opening_audit", sa.JSON(), nullable=True))
    op.add_column("import_logs", sa.Column("undone_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("import_logs", "undone_at")
    op.drop_column("import_logs", "opening_audit")
    op.drop_column("accounts", "opening_unset")
