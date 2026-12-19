"""Private evidence of a simulated run. Never included in the K4 response."""

from alembic import op

revision = "0009_virtual_runs"
down_revision = "0008_moodle"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE virtual_runs (
            attempt_id uuid PRIMARY KEY REFERENCES attempts(id),
            model text NOT NULL CHECK (model IN ('reference', 'partial')),
            profile jsonb NOT NULL,
            journal jsonb NOT NULL,
            analysis jsonb NOT NULL,
            evaluation jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE virtual_runs")
