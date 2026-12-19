"""Immutable monitor identities cannot participate in K2 operations or accept work."""

from alembic import op

revision = "0025_bench_monitor"
down_revision = "0024_bench_drain"
branch_labels = None
depends_on = None

_TARGETS = ("runner_runs", "runner_waiters", "test_requests", "bench_operations")


def upgrade() -> None:
    op.execute("""
        ALTER TABLE runner_benches
            ADD COLUMN mode text NOT NULL DEFAULT 'virtual',
            ADD COLUMN monitor_heartbeat jsonb,
            ADD CONSTRAINT passive_only CHECK (
                (mode='virtual' AND monitor_heartbeat IS NULL) OR
                (mode='monitor' AND maintenance AND heartbeat IS NULL
                    AND (monitor_heartbeat IS NULL OR (
                        monitor_heartbeat @> '{"state":"INITIALIZING","self_test":"PENDING"}'
                        AND NOT monitor_heartbeat ? 'run_id'
                    )))
            )
    """)
    op.execute("""
        CREATE FUNCTION preserve_bench_mode() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.mode<>OLD.mode OR (OLD.mode='monitor'
                AND (OLD.profile_id,OLD.lab_id)<>(NEW.profile_id,NEW.lab_id))
            THEN
                RAISE EXCEPTION 'Immutable bench mode or monitor binding' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER fixed_bench_mode BEFORE UPDATE OF mode,profile_id,lab_id
            ON runner_benches FOR EACH ROW EXECUTE FUNCTION preserve_bench_mode()
    """)
    op.execute("""
        CREATE FUNCTION require_virtual_bench() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.bench_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM runner_benches b WHERE b.bench_id=NEW.bench_id AND b.mode='virtual'
            ) THEN
                RAISE EXCEPTION 'A monitor cannot receive work' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$
    """)
    for table in _TARGETS:
        op.execute(f"""
            CREATE TRIGGER virtual_target BEFORE INSERT OR UPDATE OF bench_id
            ON {table} FOR EACH ROW EXECUTE FUNCTION require_virtual_bench()
        """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM runner_benches WHERE mode='monitor') THEN
                RAISE EXCEPTION 'Cannot turn passive monitors into virtual benches';
            END IF;
        END $$
    """)
    for table in _TARGETS:
        op.execute(f"DROP TRIGGER virtual_target ON {table}")
    op.execute("DROP FUNCTION require_virtual_bench()")
    op.execute("DROP TRIGGER fixed_bench_mode ON runner_benches")
    op.execute("DROP FUNCTION preserve_bench_mode()")
    op.execute("""
        ALTER TABLE runner_benches DROP CONSTRAINT passive_only,
            DROP COLUMN mode, DROP COLUMN monitor_heartbeat
    """)
