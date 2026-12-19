"""A short-lived grade approval is revoked with its Moodle assignment access."""

from alembic import op

revision = "0013_grade_approvals"
down_revision = "0012_evaluations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE moodle_grade_approvals (
            instance_id uuid NOT NULL,
            staff_id uuid NOT NULL,
            course_id text NOT NULL,
            assignment_id text NOT NULL,
            attempt_id uuid NOT NULL REFERENCES attempts,
            conflict_id uuid NOT NULL REFERENCES lms_results(conflict_id),
            revision bigint NOT NULL CHECK (revision > 0),
            grade jsonb NOT NULL,
            expires_at timestamptz NOT NULL DEFAULT (clock_timestamp()+interval '60 seconds'),
            PRIMARY KEY (staff_id,attempt_id),
            FOREIGN KEY (instance_id,staff_id,course_id,assignment_id)
              REFERENCES moodle_firmware_access ON DELETE CASCADE
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE moodle_grade_approvals")
