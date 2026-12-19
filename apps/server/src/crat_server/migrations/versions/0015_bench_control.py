"""Virtual bench settings and operations visible in the staff UI."""

from alembic import op

revision = "0015_bench_control"
down_revision = "0014_staff_content"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE runner_benches
          ADD COLUMN name text NOT NULL DEFAULT 'Виртуальный стенд' CHECK (btrim(name)<>''),
          ADD COLUMN revision bigint NOT NULL DEFAULT 1 CHECK (revision>0),
          ADD COLUMN created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          ADD COLUMN registered_at timestamptz,
          ADD COLUMN maintenance boolean NOT NULL DEFAULT false
    """)
    op.execute("""
        CREATE INDEX bench_listing ON runner_benches(lab_id,created_at,bench_id)
    """)
    op.execute("""
        CREATE TABLE bench_operations (
            id uuid PRIMARY KEY,
            bench_id uuid NOT NULL REFERENCES runner_benches,
            actor_id uuid NOT NULL REFERENCES staff_users,
            action text NOT NULL CHECK (action IN ('maintenance','resume','recover','self_test')),
            status text NOT NULL CHECK (status IN ('PENDING','RUNNING','SUCCEEDED','FAILED')),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX one_bench_operation ON bench_operations(bench_id)
        WHERE status IN ('PENDING','RUNNING')
    """)


def downgrade() -> None:
    op.execute("DROP TABLE bench_operations")
    op.execute("DROP INDEX bench_listing")
    op.execute("""
        ALTER TABLE runner_benches DROP COLUMN name, DROP COLUMN revision,
            DROP COLUMN created_at, DROP COLUMN registered_at, DROP COLUMN maintenance
    """)
