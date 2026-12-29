"""Planning metadata and explainable financial projections.

Revision ID: 20260918_01
Revises: 20260805_02
Create Date: 2026-09-18
"""

from alembic import op

revision = "20260918_01"
down_revision = "20260805_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE budgets ADD COLUMN IF NOT EXISTS "
        "additional_income NUMERIC(18,2) NOT NULL DEFAULT 0"
    )
    op.execute(
        "ALTER TABLE budgets ADD COLUMN IF NOT EXISTS "
        "additional_income_label VARCHAR(120)"
    )
    op.execute(
        "ALTER TABLE budget_lines ADD COLUMN IF NOT EXISTS "
        "is_temporary BOOLEAN NOT NULL DEFAULT FALSE"
    )
    op.execute(
        "ALTER TABLE budget_lines ADD COLUMN IF NOT EXISTS known_cost NUMERIC(18,2)"
    )
    op.execute(
        "ALTER TABLE budget_lines ADD COLUMN IF NOT EXISTS expected_date DATE"
    )
    op.execute(
        "ALTER TABLE budget_lines ADD COLUMN IF NOT EXISTS notes VARCHAR(400)"
    )
    op.execute(
        "ALTER TABLE recurring_items ADD COLUMN IF NOT EXISTS "
        "confidence NUMERIC(4,3) NOT NULL DEFAULT 0.500"
    )
    op.execute(
        """
        DO $$ BEGIN
          CREATE TYPE obligation_cadence AS ENUM (
            'weekly', 'biweekly', 'monthly',
            'bimonthly', 'quarterly', 'annual'
          );
        EXCEPTION WHEN duplicate_object THEN NULL;
        END $$;
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS planned_obligations (
          id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
          household_id UUID NOT NULL REFERENCES households(id) ON DELETE CASCADE,
          name VARCHAR(120) NOT NULL,
          amount NUMERIC(18,2) NOT NULL,
          cadence obligation_cadence NOT NULL,
          start_date DATE NOT NULL,
          first_due_date DATE NOT NULL,
          end_date DATE,
          category_id UUID REFERENCES categories(id) ON DELETE SET NULL,
          account_id UUID REFERENCES accounts(id) ON DELETE SET NULL,
          notes VARCHAR(400),
          is_active BOOLEAN NOT NULL DEFAULT TRUE,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          CONSTRAINT planned_obligation_positive_amount CHECK (amount > 0),
          CONSTRAINT planned_obligation_end_after_first_due
            CHECK (end_date IS NULL OR end_date >= first_due_date),
          CONSTRAINT planned_obligation_due_after_start
            CHECK (first_due_date >= start_date),
          CONSTRAINT uq_planned_obligations_id_household UNIQUE (id, household_id),
          CONSTRAINT fk_planned_obligations_category_household
            FOREIGN KEY (category_id, household_id)
            REFERENCES categories(id, household_id),
          CONSTRAINT fk_planned_obligations_account_household
            FOREIGN KEY (account_id, household_id)
            REFERENCES accounts(id, household_id)
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_planned_obligations_household "
        "ON planned_obligations(household_id, is_active)"
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS net_worth_account_snapshots (
          id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
          household_id UUID NOT NULL REFERENCES households(id) ON DELETE CASCADE,
          snapshot_date DATE NOT NULL,
          account_id UUID NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
          account_name VARCHAR(160) NOT NULL,
          kind account_kind NOT NULL,
          account_type account_type NOT NULL,
          balance NUMERIC(18,2) NOT NULL,
          contribution NUMERIC(18,2) NOT NULL,
          is_manual BOOLEAN NOT NULL,
          included BOOLEAN NOT NULL,
          CONSTRAINT uq_net_worth_account_snapshot
            UNIQUE (household_id, snapshot_date, account_id),
          CONSTRAINT fk_net_worth_snapshot_account_household
            FOREIGN KEY (account_id, household_id)
            REFERENCES accounts(id, household_id) ON DELETE CASCADE
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_net_worth_account_snapshots_household_date "
        "ON net_worth_account_snapshots(household_id, snapshot_date)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS net_worth_account_snapshots")
    op.execute("DROP TABLE IF EXISTS planned_obligations")
    op.execute("DROP TYPE IF EXISTS obligation_cadence")
    op.execute("ALTER TABLE recurring_items DROP COLUMN IF EXISTS confidence")
    op.execute("ALTER TABLE budget_lines DROP COLUMN IF EXISTS notes")
    op.execute("ALTER TABLE budget_lines DROP COLUMN IF EXISTS expected_date")
    op.execute("ALTER TABLE budget_lines DROP COLUMN IF EXISTS known_cost")
    op.execute("ALTER TABLE budget_lines DROP COLUMN IF EXISTS is_temporary")
    op.execute("ALTER TABLE budgets DROP COLUMN IF EXISTS additional_income_label")
    op.execute("ALTER TABLE budgets DROP COLUMN IF EXISTS additional_income")
