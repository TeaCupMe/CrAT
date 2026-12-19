"""Virtual runner enrollment, idempotent claims and exclusive leases."""

from alembic import op

revision = "0010_runner"
down_revision = "0009_virtual_runs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE attempts
          ADD COLUMN available_at timestamptz NOT NULL DEFAULT '-infinity',
          ADD COLUMN assignment_losses integer NOT NULL DEFAULT 0,
          ADD COLUMN flash_count integer NOT NULL DEFAULT 0
    """)
    op.execute("""
        CREATE TABLE runner_benches (
            bench_id uuid PRIMARY KEY,
            lab_id uuid NOT NULL REFERENCES laboratories,
            profile_id uuid NOT NULL REFERENCES published_versions,
            invite_digest bytea UNIQUE,
            invite_expires timestamptz,
            runner_id uuid UNIQUE,
            token_digest bytea UNIQUE,
            heartbeat jsonb,
            heartbeat_at timestamptz,
            CHECK (lab_id <> '15aee64c-147f-4bef-894b-fcfc58f9e3fa'::uuid),
            CHECK ((invite_digest IS NULL) = (invite_expires IS NULL)),
            CHECK (invite_digest IS NULL OR token_digest IS NULL)
        )
    """)
    op.execute("""
        CREATE TABLE runner_runs (
            id uuid PRIMARY KEY,
            runner_id uuid NOT NULL,
            bench_id uuid NOT NULL REFERENCES runner_benches,
            attempt_id uuid NOT NULL REFERENCES attempts,
            number integer NOT NULL CHECK (number > 0),
            assignment jsonb NOT NULL,
            expires_at timestamptz NOT NULL,
            status text NOT NULL CHECK (status IN (
                'ASSIGNED','PREPARING','FLASHING','EXECUTING','UPLOADING',
                'COMPLETED','EXPIRED','FAILED','CANCELLED'
            )),
            progress jsonb,
            failure jsonb,
            receipt jsonb,
            UNIQUE (attempt_id, number),
            CHECK ((status='COMPLETED')=(receipt IS NOT NULL))
        )
    """)
    active = "status IN ('ASSIGNED','PREPARING','FLASHING','EXECUTING','UPLOADING')"
    for name in ("bench_id", "attempt_id"):
        op.execute(f"CREATE UNIQUE INDEX active_{name} ON runner_runs({name}) WHERE {active}")
    op.execute(f"CREATE INDEX runner_expiry ON runner_runs(expires_at) WHERE {active}")
    op.execute("""
        CREATE TABLE runner_claims (
            runner_id uuid,
            request_id uuid,
            body jsonb NOT NULL,
            run_id uuid UNIQUE REFERENCES runner_runs,
            PRIMARY KEY (runner_id,request_id)
        )
    """)
    op.execute("""
        CREATE TABLE runner_renewals (
            run_id uuid REFERENCES runner_runs,
            request_id uuid,
            PRIMARY KEY (run_id,request_id)
        )
    """)


def downgrade() -> None:
    for table in ("runner_renewals", "runner_claims", "runner_runs", "runner_benches"):
        op.execute(f"DROP TABLE {table}")
    op.execute("""
        ALTER TABLE attempts
          DROP COLUMN available_at, DROP COLUMN assignment_losses, DROP COLUMN flash_count
    """)
