"""Expire outstanding invitation links before enforcing the member cap."""

from alembic import op

revision = "20261105_01"
down_revision = "20261029_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        UPDATE household_invites
        SET expires_at = now()
        WHERE accepted_at IS NULL AND expires_at > now()
    """)


def downgrade() -> None:
    # Previously issued capabilities stay expired.
    pass
