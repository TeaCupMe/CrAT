"""Persist server-side evaluations separately from the shareable LMS report."""

from alembic import op

revision = "0012_evaluations"
down_revision = "0011_runner_results"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE evaluations (
            id uuid PRIMARY KEY,
            attempt_id uuid NOT NULL REFERENCES attempts,
            run_id uuid NOT NULL REFERENCES runner_runs,
            job_id uuid NOT NULL REFERENCES background_jobs,
            revision bigint NOT NULL CHECK (revision > 0),
            analysis jsonb NOT NULL,
            evaluation jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            UNIQUE (attempt_id,revision)
        )
    """)
    op.execute("CREATE UNIQUE INDEX one_primary ON evaluations(run_id) WHERE revision=1")


def downgrade() -> None:
    op.execute("DROP TABLE evaluations")
