"""Remember replaced account feeds without changing existing household data."""
from alembic import op

revision = "20261029_01"
down_revision = "20260918_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS retired_bank_accounts (
          connection_id UUID NOT NULL,
          provider_account_id VARCHAR(255) NOT NULL,
          household_id UUID NOT NULL REFERENCES households(id) ON DELETE CASCADE,
          account_id UUID NOT NULL,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          PRIMARY KEY (connection_id, provider_account_id),
          CONSTRAINT fk_retired_bank_accounts_connection_household
            FOREIGN KEY (connection_id, household_id)
            REFERENCES institution_connections(id, household_id) ON DELETE CASCADE,
          CONSTRAINT fk_retired_bank_accounts_account_household
            FOREIGN KEY (account_id, household_id)
            REFERENCES accounts(id, household_id) ON DELETE CASCADE
        )
    """)
    op.execute("""
        ALTER TABLE transactions ADD COLUMN IF NOT EXISTS reconnect_connection_id UUID
          REFERENCES institution_connections(id) ON DELETE SET NULL
    """)
    op.execute("""
        DO $$ BEGIN
          IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'fk_transactions_reconnect_household') THEN
            ALTER TABLE transactions ADD CONSTRAINT fk_transactions_reconnect_household
              FOREIGN KEY (reconnect_connection_id, household_id)
              REFERENCES institution_connections(id, household_id);
          END IF;
        END $$;
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_transactions_reconnect "
               "ON transactions(household_id, reconnect_connection_id) "
               "WHERE reconnect_connection_id IS NOT NULL")


def downgrade() -> None:
    op.execute("ALTER TABLE transactions DROP COLUMN IF EXISTS reconnect_connection_id")
    op.execute("DROP TABLE IF EXISTS retired_bank_accounts")
