"""Let a person rename a synced merchant, and keep the name.

Revision ID: 20261108_01
Revises: 20261105_02
Create Date: 2026-11-08
"""

from alembic import op

revision = "20261108_01"
down_revision = "20261105_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Plaid's merchant matching can misname a charge. Until now the API refused
    # the rename and the next sync would have reverted it anyway.
    op.execute(
        """
        ALTER TABLE transactions
        ADD COLUMN IF NOT EXISTS merchant_overridden BOOLEAN NOT NULL DEFAULT FALSE
        """
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE transactions DROP COLUMN IF EXISTS merchant_overridden"
    )
