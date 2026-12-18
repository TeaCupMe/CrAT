"""Atomic replay of staff commands. LMS and runner keep their domain keys."""

from alembic import op

revision = "0002_rest"
down_revision = "0001_content"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE staff_command_results (
            actor_id uuid NOT NULL,
            operation text NOT NULL,
            request_key uuid NOT NULL,
            fingerprint text NOT NULL,
            response jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (actor_id, operation, request_key)
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE staff_command_results")
