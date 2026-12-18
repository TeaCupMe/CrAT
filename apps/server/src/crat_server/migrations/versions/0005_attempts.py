"""Immutable K4 receipts with separate processing state and conflict history."""

from alembic import op

revision = "0005_attempts"
down_revision = "0004_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE assignment_bindings (
            instance_id uuid NOT NULL,
            binding_id uuid NOT NULL,
            course_id text NOT NULL,
            assignment_id text NOT NULL,
            check_version_id uuid NOT NULL REFERENCES published_versions(id),
            PRIMARY KEY (instance_id, binding_id)
        )
    """)
    op.execute("""
        CREATE TABLE submission_inputs (
            attempt_id uuid PRIMARY KEY,
            instance_id uuid NOT NULL,
            binding_id uuid NOT NULL,
            assignment_id text NOT NULL,
            student_id text NOT NULL,
            external_attempt_id text NOT NULL,
            submitted_at timestamptz NOT NULL,
            registration bigint GENERATED ALWAYS AS IDENTITY,
            metadata jsonb NOT NULL CHECK (jsonb_typeof(metadata) = 'object'),
            firmware_id uuid NOT NULL UNIQUE REFERENCES artifacts(object_id),
            FOREIGN KEY (instance_id, binding_id)
                REFERENCES assignment_bindings(instance_id, binding_id),
            UNIQUE (instance_id, assignment_id, student_id, external_attempt_id)
        )
    """)
    op.execute("""
        CREATE INDEX submission_fifo
        ON submission_inputs(submitted_at, registration, attempt_id)
    """)
    op.execute("""
        CREATE TABLE attempts (
            id uuid PRIMARY KEY REFERENCES submission_inputs(attempt_id),
            status text NOT NULL CHECK (status IN (
                'QUEUED', 'REJECTED', 'RUNNING', 'EVALUATING', 'COMPLETED',
                'TECHNICAL_ERROR', 'INCONCLUSIVE', 'CONFIGURATION_ERROR'
            )),
            feedback text,
            grade jsonb,
            CHECK ((status = 'COMPLETED') = (grade IS NOT NULL)),
            CHECK (status <> 'REJECTED' OR feedback IS NOT NULL)
        )
    """)
    op.execute("""
        CREATE TABLE submission_conflicts (
            attempt_id uuid NOT NULL REFERENCES submission_inputs(attempt_id),
            received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            metadata jsonb NOT NULL CHECK (jsonb_typeof(metadata) = 'object')
        )
    """)
    op.execute("""
        CREATE FUNCTION reject_submission_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Submission inputs are immutable' USING ERRCODE = '23514';
        END;
        $$
    """)
    for table in ("assignment_bindings", "submission_inputs", "submission_conflicts"):
        op.execute(f"""
            CREATE TRIGGER immutable_{table}
            BEFORE UPDATE OR DELETE OR TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION reject_submission_change()
        """)


def downgrade() -> None:
    op.execute("DROP TABLE submission_conflicts")
    op.execute("DROP TABLE attempts")
    op.execute("DROP TABLE submission_inputs")
    op.execute("DROP TABLE assignment_bindings")
    op.execute("DROP FUNCTION reject_submission_change()")
