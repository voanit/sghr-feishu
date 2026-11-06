"""Add Offer template type for fresh graduate, social and intern notices."""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0047"
down_revision = "0046"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "offers",
        sa.Column("offer_type", sa.String(24), nullable=False, server_default="social"),
    )


def downgrade() -> None:
    op.drop_column("offers", "offer_type")
