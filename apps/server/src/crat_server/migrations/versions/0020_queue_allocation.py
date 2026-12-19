"""Short-lived claims, explicit route tags and diagnostic quotas."""

from alembic import op

revision = "0020_queue_allocation"
down_revision = "0019_runner_protocol"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE runner_benches
        ADD COLUMN priority_streak integer NOT NULL DEFAULT 0 CHECK(priority_streak>=0),
        ADD COLUMN queue_tags text[] NOT NULL DEFAULT '{}'
    """)
    op.execute("ALTER TABLE lms_checks ADD COLUMN queue_tags text[] NOT NULL DEFAULT '{}'")
    op.execute("""
        CREATE TABLE runner_waiters (
            bench_id uuid PRIMARY KEY REFERENCES runner_benches,
            runner_id uuid NOT NULL,
            request_id uuid NOT NULL,
            request jsonb NOT NULL,
            heartbeat_at timestamptz NOT NULL,
            ticket bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
            expires_at timestamptz NOT NULL DEFAULT clock_timestamp()+interval '5 seconds'
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE runner_waiters")
    op.execute("ALTER TABLE lms_checks DROP COLUMN queue_tags")
    op.execute("ALTER TABLE runner_benches DROP COLUMN queue_tags,DROP COLUMN priority_streak")
