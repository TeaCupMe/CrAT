"""Scope student file reads to a laboratory and a recent Moodle decision."""

from alembic import op

revision = "0007_firmware_access"
down_revision = "0006_lms_keys"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Old bindings have no trustworthy laboratory. They remain valid for LMS delivery.
    op.execute("ALTER TABLE assignment_bindings ADD COLUMN lab_id uuid REFERENCES laboratories")
    op.execute("""
        CREATE TABLE moodle_firmware_access (
            instance_id uuid REFERENCES lms_keys ON DELETE CASCADE,
            staff_id uuid REFERENCES staff_users,
            course_id text NOT NULL,
            assignment_id text NOT NULL,
            link_id uuid NOT NULL,
            checked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (instance_id,staff_id,course_id,assignment_id)
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE moodle_firmware_access")
    op.execute("ALTER TABLE assignment_bindings DROP COLUMN lab_id")
