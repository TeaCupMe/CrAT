"""Reobserve disputed grades without erasing the previous observation or its decision."""

from alembic import op

revision = "0018_grade_decisions"
down_revision = "0017_recalculations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE moodle_grade_approvals
            ADD COLUMN action text NOT NULL DEFAULT 'manual'
            CHECK (action IN ('manual','accept_moodle','rescale_auto'))
    """)
    op.execute("""
        CREATE TABLE replaced_grade_conflicts (
            id uuid PRIMARY KEY,
            attempt_id uuid NOT NULL REFERENCES attempts,
            conflict jsonb NOT NULL,
            replacement uuid UNIQUE NOT NULL,
            replaced_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("""
        CREATE TABLE grade_decisions (
            attempt_id uuid,
            revision bigint,
            actor_id uuid NOT NULL REFERENCES staff_users,
            conflict_id uuid UNIQUE NOT NULL REFERENCES lms_results(conflict_id),
            action text NOT NULL CHECK (action IN ('manual','accept_moodle','rescale_auto')),
            reason text NOT NULL CHECK (btrim(reason)<>''),
            source_revision bigint,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(attempt_id,revision),
            FOREIGN KEY(attempt_id,revision) REFERENCES lms_results,
            FOREIGN KEY(attempt_id,source_revision) REFERENCES lms_results,
            CHECK ((action='rescale_auto')=(source_revision IS NOT NULL)),
            CHECK (source_revision<revision)
        )
    """)
    for table in ("grade_decisions", "replaced_grade_conflicts"):
        op.execute(f"""
            CREATE TRIGGER immutable_{table}
            BEFORE UPDATE OR DELETE OR TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION reject_submission_change()
        """)


def downgrade() -> None:
    # Older versions cannot distinguish a manual grant from a scale conversion.
    op.execute("DELETE FROM moodle_grade_approvals")
    op.execute("ALTER TABLE moodle_grade_approvals DROP COLUMN action")
    op.execute("DROP TABLE grade_decisions")
    op.execute("DROP TABLE replaced_grade_conflicts")
