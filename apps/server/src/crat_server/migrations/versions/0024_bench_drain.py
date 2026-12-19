"""Pin a deferred maintenance command to its exact active run."""

from alembic import op

revision = "0024_bench_drain"
down_revision = "0023_queue_monitor"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE bench_operations
        ADD COLUMN drain_run_id uuid UNIQUE REFERENCES runner_runs
        CHECK(drain_run_id IS NULL OR (action='maintenance' AND status IN ('PENDING','SUCCEEDED')))
    """)


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM bench_operations WHERE drain_run_id IS NOT NULL) THEN
                RAISE EXCEPTION 'Cannot discard scheduled maintenance';
            END IF;
        END $$
    """)
    op.execute("ALTER TABLE bench_operations DROP COLUMN drain_run_id")
