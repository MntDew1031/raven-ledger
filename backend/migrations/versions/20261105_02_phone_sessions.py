"""Add PostgreSQL phone credentials without changing browser sessions."""

from alembic import op

revision = "20261105_02"
down_revision = "20261105_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE IF NOT EXISTS device_pairing_codes (
  user_id UUID PRIMARY KEY,
  household_id UUID NOT NULL,
  code_hash CHAR(64) NOT NULL,
  expires_at TIMESTAMPTZ NOT NULL,
  attempts SMALLINT NOT NULL,
  FOREIGN KEY (household_id, user_id)
    REFERENCES household_members(household_id, user_id) ON DELETE CASCADE
)
    """)
    op.execute("""
CREATE TABLE IF NOT EXISTS device_sessions (
  id UUID PRIMARY KEY,
  user_id UUID NOT NULL,
  household_id UUID NOT NULL,
  name VARCHAR(80) NOT NULL,
  access_hash CHAR(64) NOT NULL UNIQUE,
  access_expires_at TIMESTAMPTZ NOT NULL,
  created_at TIMESTAMPTZ NOT NULL,
  last_used_at TIMESTAMPTZ NOT NULL,
  expires_at TIMESTAMPTZ NOT NULL,
  FOREIGN KEY (household_id, user_id)
    REFERENCES household_members(household_id, user_id) ON DELETE CASCADE
)
    """)
    op.execute("""
CREATE INDEX IF NOT EXISTS ix_device_sessions_user_id ON device_sessions(user_id)
    """)
    op.execute("""
CREATE TABLE IF NOT EXISTS device_refresh_tokens (
  token_hash CHAR(64) PRIMARY KEY,
  device_id UUID NOT NULL REFERENCES device_sessions(id) ON DELETE CASCADE,
  rotated_at TIMESTAMPTZ
)
    """)
    op.execute("""
CREATE INDEX IF NOT EXISTS ix_device_refresh_tokens_device_id ON device_refresh_tokens(device_id)
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS device_refresh_tokens")
    op.execute("DROP TABLE IF EXISTS device_sessions")
    op.execute("DROP TABLE IF EXISTS device_pairing_codes")
