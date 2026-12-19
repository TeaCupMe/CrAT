"""Queue residence time, observed incidents and per-user receipts."""

from alembic import op

revision = "0023_queue_monitor"
down_revision = "0022_instrument_health"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE INDEX queue_predecessors ON submission_inputs
            (instance_id,assignment_id,student_id,submitted_at,registration,attempt_id)
    """)
    # Arrival in CrAT can be much later than the Moodle submission time.
    op.execute("ALTER TABLE attempts ADD COLUMN queued_at timestamptz NOT NULL DEFAULT now()")
    op.execute("""
        CREATE TABLE queue_incidents(
            lab_id uuid REFERENCES laboratories,
            code text CHECK(code IN ('BENCH_FAULT','INSTRUMENT_FAULT','NO_CAPACITY','LONG_WAIT')),
            target_id uuid,
            instrument text NOT NULL DEFAULT '',
            started_at timestamptz NOT NULL,
            PRIMARY KEY(lab_id,code,target_id,instrument)
        )
    """)
    op.execute("""
        CREATE TABLE queue_notifications(
            id uuid PRIMARY KEY,
            lab_id uuid NOT NULL REFERENCES laboratories,
            code text NOT NULL
                CHECK(code IN ('BENCH_FAULT','INSTRUMENT_FAULT','NO_CAPACITY','LONG_WAIT')),
            severity text NOT NULL CHECK(severity IN ('WARNING','CRITICAL')),
            target_id uuid NOT NULL,
            instrument text NOT NULL DEFAULT '',
            created_at timestamptz NOT NULL,
            resolved_at timestamptz
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX open_alert ON queue_notifications(lab_id,code,target_id,instrument)
        WHERE resolved_at IS NULL
    """)
    op.execute("CREATE INDEX alert_order ON queue_notifications(lab_id,created_at DESC,id DESC)")
    op.execute("""
        CREATE TABLE notification_reads(
            notification_id uuid REFERENCES queue_notifications,
            staff_id uuid REFERENCES staff_users,
            read_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(notification_id,staff_id)
        )
    """)


def downgrade() -> None:
    op.execute("DROP INDEX queue_predecessors")
    op.execute("DROP TABLE notification_reads")
    op.execute("DROP TABLE queue_notifications")
    op.execute("DROP TABLE queue_incidents")
    op.execute("ALTER TABLE attempts DROP COLUMN queued_at")
