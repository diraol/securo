"""Workspace-scoped rule references."""

import sqlalchemy as sa
from alembic import op

revision = "177"
down_revision = "176"


def upgrade() -> None:
    op.add_column("rules", sa.Column("external_source", sa.String(100)))
    op.add_column("rules", sa.Column("external_id", sa.String(255)))
    op.create_check_constraint(
        "ck_rule_reference", "rules", "(external_source IS NULL) = (external_id IS NULL)"
    )
    op.create_unique_constraint(
        "uq_rule_reference", "rules", ["workspace_id", "external_source", "external_id"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_rule_reference", "rules", type_="unique")
    op.drop_constraint("ck_rule_reference", "rules", type_="check")
    op.drop_column("rules", "external_id")
    op.drop_column("rules", "external_source")
