"""Immutable K6 input, proposals and approvals for saved-run recalculation."""

from alembic import op

revision = "0017_recalculations"
down_revision = "0016_report_policy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE staff_recalculations (
            id uuid PRIMARY KEY,
            actor_id uuid NOT NULL REFERENCES staff_users,
            job_id uuid UNIQUE NOT NULL REFERENCES background_jobs,
            rubric_id uuid NOT NULL REFERENCES published_versions,
            engine_version text NOT NULL,
            attempt_ids uuid[] NOT NULL CHECK (cardinality(attempt_ids) BETWEEN 1 AND 100),
            preview_id uuid REFERENCES staff_recalculations,
            selected uuid[],
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            CHECK ((preview_id IS NULL) = (selected IS NULL)),
            CHECK (cardinality(selected) = cardinality(attempt_ids))
        )
    """)
    op.execute("""
        CREATE TABLE recalculation_rows (
            operation_id uuid REFERENCES staff_recalculations,
            attempt_id uuid REFERENCES attempts,
            proposal jsonb NOT NULL,
            evaluation_id uuid UNIQUE,
            evaluation jsonb,
            run_id uuid REFERENCES runner_runs,
            PRIMARY KEY (operation_id,attempt_id),
            UNIQUE (evaluation_id,attempt_id),
            CHECK ((evaluation_id IS NULL) = (evaluation IS NULL)),
            CHECK ((proposal->>'attempt_id')::uuid = attempt_id),
            CHECK ((proposal->>'evaluation_id')::uuid IS NOT DISTINCT FROM evaluation_id)
        )
    """)
    op.execute("""
        CREATE TABLE confirmed_recalculations (
            operation_id uuid NOT NULL REFERENCES staff_recalculations,
            attempt_id uuid,
            revision bigint,
            evaluation_id uuid UNIQUE NOT NULL,
            PRIMARY KEY (attempt_id,revision),
            FOREIGN KEY (attempt_id,revision) REFERENCES lms_results,
            FOREIGN KEY (evaluation_id,attempt_id)
                REFERENCES recalculation_rows(evaluation_id,attempt_id)
        )
    """)
    for table in ("staff_recalculations", "recalculation_rows", "confirmed_recalculations"):
        op.execute(f"""
            CREATE TRIGGER immutable_{table}
            BEFORE UPDATE OR DELETE OR TRUNCATE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION reject_submission_change()
        """)


def downgrade() -> None:
    op.execute("DROP TABLE confirmed_recalculations")
    op.execute("DROP TABLE recalculation_rows")
    op.execute("DROP TABLE staff_recalculations")
