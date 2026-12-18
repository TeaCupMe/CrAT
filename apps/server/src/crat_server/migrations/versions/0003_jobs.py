"""Durable work queue, independent of physical run reservations."""

from alembic import op

revision = "0003_jobs"
down_revision = "0002_rest"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE background_jobs (
            id uuid PRIMARY KEY,
            job_key text NOT NULL UNIQUE,
            request jsonb NOT NULL CHECK (jsonb_typeof(request) = 'object'),
            status text NOT NULL DEFAULT 'PENDING'
                CHECK (status IN ('PENDING','RUNNING','RETRY_WAIT','SUCCEEDED','FAILED')),
            generation bigint NOT NULL DEFAULT 1 CHECK (generation > 0),
            max_tries integer NOT NULL CHECK (max_tries BETWEEN 1 AND 20),
            tries integer NOT NULL DEFAULT 0 CHECK (tries BETWEEN 0 AND max_tries),
            available_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            worker_id uuid,
            token uuid,
            expires_at timestamptz,
            last_error text,
            CHECK (num_nonnulls(worker_id,token,expires_at) =
                   CASE WHEN status='RUNNING' THEN 3 ELSE 0 END),
            CHECK ((status='PENDING') = (tries=0)),
            CHECK (status <> 'RETRY_WAIT' OR tries < max_tries),
            CHECK (status NOT IN ('RETRY_WAIT','FAILED') OR last_error IS NOT NULL),
            CHECK (status NOT IN ('PENDING','SUCCEEDED') OR last_error IS NULL)
        )
    """)
    op.execute("""
        CREATE INDEX jobs_ready ON background_jobs (available_at,id)
        WHERE status IN ('PENDING','RETRY_WAIT')
    """)
    op.execute("""
        CREATE INDEX jobs_expired ON background_jobs (expires_at,id) WHERE status='RUNNING'
    """)


def downgrade() -> None:
    op.execute("DROP TABLE background_jobs")
