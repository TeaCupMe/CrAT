"""Bounded public projections per binding and immutable snapshots per attempt."""

from alembic import op

revision = "0016_report_policy"
down_revision = "0015_bench_control"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE lms_current_bindings
        ADD COLUMN created_at timestamptz NOT NULL DEFAULT clock_timestamp()
    """)
    op.execute("""
        CREATE TABLE assignment_policies (
            instance_id uuid,
            binding_id uuid,
            revision bigint CHECK (revision>1),
            actor_id uuid NOT NULL REFERENCES staff_users,
            mode text NOT NULL CHECK (mode IN ('minimal','educational','extended')),
            criteria text[] NOT NULL,
            details text[] NOT NULL,
            changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(instance_id,binding_id,revision),
            FOREIGN KEY(instance_id,binding_id) REFERENCES assignment_bindings,
            CHECK (mode<>'minimal' OR cardinality(criteria)=0),
            CHECK (mode='extended' OR cardinality(details)=0)
        )
    """)
    op.execute("""
        CREATE TABLE submission_policies (
            attempt_id uuid PRIMARY KEY REFERENCES submission_inputs,
            revision bigint NOT NULL CHECK (revision>0),
            mode text NOT NULL CHECK (mode IN ('minimal','educational','extended')),
            criteria text[] NOT NULL,
            details text[] NOT NULL
        )
    """)
    # Leave delivered results as-is. Freeze the old publication defaults for queued work.
    op.execute("""
        INSERT INTO submission_policies(attempt_id,revision,mode,criteria,details)
        SELECT i.attempt_id,1,coalesce(c.report_mode,'minimal'),
               coalesce(c.public_criteria,'{}'),'{}'
        FROM submission_inputs i JOIN assignment_bindings b USING(instance_id,binding_id)
        LEFT JOIN lms_checks c ON c.lab_id=b.lab_id AND c.check_version_id=b.check_version_id
    """)
    for table in ("assignment_policies", "submission_policies"):
        op.execute(f"""
            CREATE TRIGGER immutable_{table}
            BEFORE UPDATE OR DELETE OR TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION reject_submission_change()
        """)


def downgrade() -> None:
    op.execute("DROP TABLE submission_policies")
    op.execute("DROP TABLE assignment_policies")
    op.execute("ALTER TABLE lms_current_bindings DROP COLUMN created_at")
