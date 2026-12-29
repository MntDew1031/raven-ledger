"""Person-confirmed paycheck identities for adaptive monthly income.

Revision ID: 20260918_02
Revises: 20260918_01
Create Date: 2026-09-18
"""

from alembic import op

revision = "20260918_02"
down_revision = "20260918_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM pg_constraint
            WHERE conrelid = 'income_sources'::regclass
              AND conname = 'uq_income_sources_id_household'
          ) THEN
            IF NOT EXISTS (
              SELECT 1 FROM pg_constraint
              WHERE conrelid = 'income_sources'::regclass
                AND conname = 'uq_income_sources_id_household'
                AND contype = 'u' AND NOT condeferrable
                AND conkey = ARRAY[
                  (SELECT attnum FROM pg_attribute WHERE attrelid = 'income_sources'::regclass AND attname = 'id'),
                  (SELECT attnum FROM pg_attribute WHERE attrelid = 'income_sources'::regclass AND attname = 'household_id')
                ]::smallint[]
            ) THEN
              RAISE EXCEPTION 'uq_income_sources_id_household has an unexpected definition';
            END IF;
          ELSE
            ALTER TABLE income_sources ADD CONSTRAINT
              uq_income_sources_id_household UNIQUE (id, household_id);
          END IF;
        END $$;
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS income_source_matches (
          id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
          household_id UUID NOT NULL REFERENCES households(id) ON DELETE CASCADE,
          income_source_id UUID NOT NULL REFERENCES income_sources(id) ON DELETE CASCADE,
          sample_transaction_id UUID NOT NULL REFERENCES transactions(id) ON DELETE CASCADE,
          merchant_key VARCHAR(255) NOT NULL,
          sample_label VARCHAR(255) NOT NULL,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          CONSTRAINT uq_income_source_matches_identity
            UNIQUE (household_id, merchant_key),
          CONSTRAINT fk_income_source_matches_source_household
            FOREIGN KEY (income_source_id, household_id)
            REFERENCES income_sources(id, household_id) ON DELETE CASCADE,
          CONSTRAINT fk_income_source_matches_transaction_household
            FOREIGN KEY (sample_transaction_id, household_id)
            REFERENCES transactions(id, household_id) ON DELETE CASCADE
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_income_source_matches_household "
        "ON income_source_matches(household_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_income_source_matches_source "
        "ON income_source_matches(income_source_id)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS income_source_matches")
    op.execute(
        "ALTER TABLE income_sources DROP CONSTRAINT IF EXISTS "
        "uq_income_sources_id_household"
    )
