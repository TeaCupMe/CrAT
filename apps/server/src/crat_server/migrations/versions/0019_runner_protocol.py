"""Pin K2 negotiation to each registration and retain it for historical K3 replay."""

from alembic import op

revision = "0019_runner_protocol"
down_revision = "0018_grade_decisions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("runner_benches", "runner_runs"):
        op.execute(f"""
            ALTER TABLE {table} ADD COLUMN protocol_version text NOT NULL DEFAULT '1.0'
            CHECK (protocol_version IN ('1.0', '1.1'))
        """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM runner_runs WHERE protocol_version = '1.1')
              OR EXISTS (SELECT 1 FROM runner_benches
                         WHERE protocol_version = '1.1' AND token_digest IS NOT NULL)
            THEN
                RAISE EXCEPTION 'Cannot discard registrations or runs pinned to K2 1.1';
            END IF;
        END $$
    """)
    op.execute("ALTER TABLE runner_runs DROP COLUMN protocol_version")
    op.execute("ALTER TABLE runner_benches DROP COLUMN protocol_version")
