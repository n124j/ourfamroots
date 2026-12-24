"""Add users.deletion_confirmed_at: when the user confirmed deleting their own
account. The daily retention job permanently erases accounts 30 days after
this timestamp. Admin deactivation never sets it, so deactivated accounts are
not purged automatically.

Revision ID: 0058
Revises: 0057
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0058"
down_revision = "0057"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("deletion_confirmed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_users_deletion_confirmed_at",
        "users",
        ["deletion_confirmed_at"],
        postgresql_where=sa.text("deletion_confirmed_at IS NOT NULL"),
    )
    op.create_index("ix_login_events_event_type_occurred_at", "login_events", ["event_type", "occurred_at"])


def downgrade() -> None:
    op.drop_index("ix_login_events_event_type_occurred_at", table_name="login_events")
    op.drop_index("ix_users_deletion_confirmed_at", table_name="users")
    op.drop_column("users", "deletion_confirmed_at")
