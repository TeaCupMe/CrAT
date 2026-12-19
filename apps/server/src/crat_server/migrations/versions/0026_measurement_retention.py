"""Course boundaries, source holds, retained descriptors and post-commit file disposal."""

from alembic import op

revision = "0026_measurement_retention"
down_revision = "0025_bench_monitor"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE retention_courses (
          lab_id uuid REFERENCES laboratories,
          instance_id uuid,
          course_id text,
          ended_at timestamptz,
          PRIMARY KEY(lab_id,instance_id,course_id)
        )
    """)
    for table in ("attempts", "test_requests"):
        op.execute(f"""
            ALTER TABLE {table}
              ADD COLUMN retention_revision bigint NOT NULL DEFAULT 1 CHECK(retention_revision>0),
              ADD COLUMN protected boolean NOT NULL DEFAULT false,
              ADD COLUMN retention_checked_at timestamptz NOT NULL DEFAULT '-infinity'
        """)
        op.execute(f"CREATE INDEX {table}_retention ON {table}(retention_checked_at,id)")
    op.execute("""
        CREATE FUNCTION record_closed_time() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.status IN ('COMPLETED','SUCCEEDED','FAILED','CANCELLED','EXPIRED') THEN
                NEW.closed_at=clock_timestamp();
            END IF;
            RETURN NEW;
        END $$
    """)
    # Legacy rows lack a trustworthy close time. Give them the full window at upgrade.
    for table in ("runner_runs", "test_requests"):
        op.execute(f"ALTER TABLE {table} ADD COLUMN closed_at timestamptz")
        op.execute(f"""
            UPDATE {table} SET closed_at=clock_timestamp()
            WHERE status IN ('COMPLETED','SUCCEEDED','FAILED','CANCELLED','EXPIRED')
        """)
        op.execute(f"""
            CREATE TRIGGER set_closed_time BEFORE INSERT OR UPDATE OF status ON {table}
              FOR EACH ROW EXECUTE FUNCTION record_closed_time()
        """)
    op.execute("ALTER TABLE virtual_runs ALTER COLUMN journal DROP NOT NULL")
    op.execute("""
        CREATE TABLE retention_events (
          id uuid PRIMARY KEY,
          job_id uuid NOT NULL REFERENCES background_jobs,
          attempt_id uuid REFERENCES attempts,
          test_id uuid REFERENCES test_requests,
          run_id uuid,
          kind text NOT NULL CHECK(kind IN ('measurements','firmware','diagnostics')),
          expires_at timestamptz NOT NULL,
          deleted_at timestamptz NOT NULL,
          descriptors jsonb,
          CHECK(num_nonnulls(attempt_id,test_id)=1),
          UNIQUE NULLS NOT DISTINCT (attempt_id,test_id,kind,run_id)
        )
    """)
    op.execute("""
        CREATE TRIGGER immutable_retention_events
        BEFORE UPDATE OR DELETE OR TRUNCATE ON retention_events
        FOR EACH STATEMENT EXECUTE FUNCTION reject_submission_change()
    """)
    op.execute("""
        CREATE TABLE retention_files (
          object_id uuid PRIMARY KEY REFERENCES artifacts,
          event_id uuid NOT NULL REFERENCES retention_events,
          disposed_at timestamptz,
          retry_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          failures integer NOT NULL DEFAULT 0
        )
    """)
    op.execute("""
        CREATE INDEX pending_disposals ON retention_files(retry_at,object_id)
        WHERE disposed_at IS NULL
    """)
    op.execute("CREATE INDEX test_image ON test_requests(firmware_id)")


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM retention_events) OR EXISTS(SELECT FROM retention_courses)
                OR EXISTS (SELECT FROM attempts WHERE protected)
                OR EXISTS (SELECT FROM test_requests WHERE protected)
            THEN
                RAISE EXCEPTION 'Cannot discard retention settings or removal history';
            END IF;
        END $$
    """)
    op.execute("DROP INDEX test_image")
    op.execute("DROP TABLE retention_files")
    op.execute("DROP TABLE retention_events")
    op.execute("ALTER TABLE virtual_runs ALTER COLUMN journal SET NOT NULL")
    for table in ("runner_runs", "test_requests"):
        op.execute(f"DROP TRIGGER set_closed_time ON {table}")
        op.execute(f"ALTER TABLE {table} DROP COLUMN closed_at")
    op.execute("DROP FUNCTION record_closed_time()")
    for table in ("attempts", "test_requests"):
        op.execute(f"""
            ALTER TABLE {table} DROP COLUMN retention_revision, DROP COLUMN protected,
              DROP COLUMN retention_checked_at
        """)
    op.execute("DROP TABLE retention_courses")
