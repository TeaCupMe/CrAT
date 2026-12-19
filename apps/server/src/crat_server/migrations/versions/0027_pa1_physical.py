"""Isolate the single-use PA1 hardware admission and preserve run provenance."""

from alembic import op

revision = "0027_pa1_physical"
down_revision = "0026_measurement_retention"
branch_labels = None
depends_on = None

_LAB = "b225b74f-fa25-4c34-8b3d-55ba8e5f5c18"
_PASSIVE = """
    (mode='virtual' AND monitor_heartbeat IS NULL) OR
    (mode='monitor' AND maintenance AND heartbeat IS NULL
        AND (monitor_heartbeat IS NULL OR (
            monitor_heartbeat @> '{"state":"INITIALIZING","self_test":"PENDING"}'
            AND NOT monitor_heartbeat ? 'run_id'
        )))
"""


def upgrade() -> None:
    op.execute(f"""
        ALTER TABLE runner_benches DROP CONSTRAINT passive_only,
        ADD CONSTRAINT passive_only CHECK (
            (lab_id <> '{_LAB}' AND ({_PASSIVE})) OR
            (lab_id = '{_LAB}' AND mode='physical' AND monitor_heartbeat IS NULL)
        )
    """)
    op.execute("""
        CREATE TABLE pa1_control (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            check_version_id uuid NOT NULL UNIQUE REFERENCES published_versions,
            profile_id uuid NOT NULL UNIQUE REFERENCES published_versions
        )
    """)
    op.execute("""
        CREATE TABLE pa1_permits (
            attempt_id uuid PRIMARY KEY REFERENCES attempts,
            bench_id uuid NOT NULL UNIQUE REFERENCES runner_benches,
            actor_id uuid NOT NULL REFERENCES staff_users,
            issued_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            expires_at timestamptz NOT NULL,
            CHECK (expires_at > issued_at AND expires_at <= issued_at + interval '15 minutes')
        )
    """)
    op.execute("""
        ALTER TABLE runner_runs
        ADD COLUMN mode text NOT NULL DEFAULT 'virtual' CHECK(mode IN ('virtual','physical')),
        ADD COLUMN runner_version text,
        ADD CONSTRAINT physical_identity CHECK (mode<>'physical' OR
          (runner_version IS NOT NULL AND protocol_version='1.1' AND attempt_id IS NOT NULL))
    """)
    op.execute("""
        CREATE UNIQUE INDEX pa1_single_run ON runner_runs(attempt_id) WHERE mode='physical'
    """)
    op.execute("""
        CREATE FUNCTION fixed_pa1_profile() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.mode='physical' AND OLD.profile_id<>NEW.profile_id THEN
                RAISE EXCEPTION 'Immutable physical profile' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER fixed_pa1_profile BEFORE UPDATE OF profile_id ON runner_benches
        FOR EACH ROW EXECUTE FUNCTION fixed_pa1_profile()
    """)
    op.execute("DROP TRIGGER virtual_target ON runner_runs")
    op.execute(f"""
        CREATE FUNCTION fixed_run_mode() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP='UPDATE' THEN
                IF (NEW.mode,NEW.runner_version,NEW.bench_id,NEW.attempt_id,NEW.runner_id)
                    IS DISTINCT FROM
                   (OLD.mode,OLD.runner_version,OLD.bench_id,OLD.attempt_id,OLD.runner_id) THEN
                    RAISE EXCEPTION 'Immutable run identity' USING ERRCODE='23514';
                END IF;
                RETURN NEW;
            END IF;
            IF NOT EXISTS (
                SELECT FROM runner_benches b WHERE b.bench_id=NEW.bench_id AND b.mode=NEW.mode
            ) OR (NEW.mode='physical' AND NOT EXISTS (
                SELECT FROM pa1_permits p JOIN runner_benches b USING(bench_id)
                JOIN submission_inputs i USING(attempt_id)
                JOIN assignment_bindings a USING(instance_id,binding_id)
                JOIN pa1_control c ON c.check_version_id=a.check_version_id
                WHERE p.attempt_id=NEW.attempt_id AND p.bench_id=NEW.bench_id
                AND b.profile_id=c.profile_id AND b.runner_id=NEW.runner_id
                AND p.expires_at>clock_timestamp() AND a.lab_id='{_LAB}'
            )) OR (NEW.mode='virtual' AND EXISTS (
                SELECT FROM submission_inputs i
                JOIN assignment_bindings a USING(instance_id,binding_id)
                WHERE i.attempt_id=NEW.attempt_id AND a.lab_id='{_LAB}'
            )) THEN
                RAISE EXCEPTION 'Run outside admitted mode' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER fixed_run_mode BEFORE INSERT OR UPDATE OF
        mode,runner_version,bench_id,attempt_id,runner_id ON runner_runs
        FOR EACH ROW EXECUTE FUNCTION fixed_run_mode()
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM pa1_control) OR
                EXISTS (SELECT FROM runner_benches WHERE mode='physical') THEN
                RAISE EXCEPTION 'Cannot downgrade provisioned hardware to virtual';
            END IF;
        END $$
    """)
    op.execute("DROP TRIGGER fixed_run_mode ON runner_runs")
    op.execute("DROP FUNCTION fixed_run_mode()")
    op.execute("""
        CREATE TRIGGER virtual_target BEFORE INSERT OR UPDATE OF bench_id
        ON runner_runs FOR EACH ROW EXECUTE FUNCTION require_virtual_bench()
    """)
    op.execute("DROP TRIGGER fixed_pa1_profile ON runner_benches")
    op.execute("DROP FUNCTION fixed_pa1_profile()")
    op.execute("ALTER TABLE runner_runs DROP COLUMN mode, DROP COLUMN runner_version")
    op.execute("DROP TABLE pa1_permits, pa1_control")
    op.execute(f"""
        ALTER TABLE runner_benches DROP CONSTRAINT passive_only,
        ADD CONSTRAINT passive_only CHECK ({_PASSIVE})
    """)
