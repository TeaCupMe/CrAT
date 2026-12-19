"""Staff virtual tests share K2 leases and K3 receipts, never student attempts."""

from alembic import op

revision = "0021_test_runs"
down_revision = "0020_queue_allocation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE test_requests (
            id uuid PRIMARY KEY,
            actor_id uuid NOT NULL REFERENCES staff_users,
            lab_id uuid NOT NULL REFERENCES laboratories,
            bench_id uuid REFERENCES runner_benches,
            profile_id uuid NOT NULL REFERENCES published_versions,
            rubric_id uuid REFERENCES published_versions,
            scenario_item uuid NOT NULL REFERENCES content_items,
            scenario_version_id uuid REFERENCES published_versions,
            scenario_ref jsonb NOT NULL,
            source_yaml text NOT NULL,
            channels jsonb NOT NULL,
            phase_journal boolean NOT NULL,
            firmware_id uuid NOT NULL REFERENCES artifacts,
            status text NOT NULL CHECK(status IN ('PENDING','RUNNING','SUCCEEDED','FAILED')),
            ticket bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("""
        CREATE INDEX pending_tests ON test_requests(lab_id,profile_id,ticket)
        WHERE status='PENDING'
    """)
    op.execute("""
        ALTER TABLE runner_runs
        ALTER COLUMN attempt_id DROP NOT NULL,
        ADD COLUMN test_id uuid UNIQUE REFERENCES test_requests,
        ADD CONSTRAINT single_origin CHECK (
            (attempt_id IS NULL) <> (test_id IS NULL) AND (test_id IS NULL OR test_id=id)
        )
    """)


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM test_requests) THEN
                RAISE EXCEPTION 'Cannot discard staff test requests';
            END IF;
        END $$
    """)
    op.execute("""
        ALTER TABLE runner_runs DROP CONSTRAINT single_origin,
        DROP COLUMN test_id, ALTER COLUMN attempt_id SET NOT NULL
    """)
    op.execute("DROP TABLE test_requests")
