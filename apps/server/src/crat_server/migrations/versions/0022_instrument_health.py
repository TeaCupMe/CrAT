"""Q3. Persist consecutive incidents and one audited extra flash per attempt."""

from alembic import op

revision = "0022_instrument_health"
down_revision = "0021_test_runs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE runner_benches ADD COLUMN faults jsonb NOT NULL DEFAULT '{}'
    """)
    op.execute("""
        CREATE TABLE extra_runs(
            attempt_id uuid PRIMARY KEY REFERENCES attempts,
            operation_id uuid NOT NULL UNIQUE,
            actor_id uuid NOT NULL REFERENCES staff_users,
            losses_before integer NOT NULL CHECK(losses_before>=0),
            flashes_before integer NOT NULL CHECK(flashes_before>=0),
            requested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            consumed_by uuid UNIQUE REFERENCES runner_runs
        )
    """)


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM extra_runs)
               OR EXISTS (SELECT 1 FROM runner_benches WHERE faults<>'{}'::jsonb)
            THEN
                RAISE EXCEPTION 'Cannot discard health incidents or extra run authorizations';
            END IF;
        END $$
    """)
    op.execute("DROP TABLE extra_runs")
    op.execute("ALTER TABLE runner_benches DROP COLUMN faults")
