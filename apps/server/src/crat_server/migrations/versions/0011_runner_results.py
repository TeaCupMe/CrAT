"""K3 resumable transfers. Keep artifact coordinates private to each run."""

from alembic import op

revision = "0011_runner_results"
down_revision = "0010_runner"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE runner_manifests (
            run_id uuid PRIMARY KEY REFERENCES runner_runs,
            artifact_id uuid UNIQUE NOT NULL REFERENCES artifacts
        )
    """)
    op.execute("""
        CREATE TABLE runner_parts (
            run_id uuid REFERENCES runner_manifests,
            object_id uuid,
            part_index integer CHECK (part_index >= 0),
            artifact_id uuid UNIQUE NOT NULL REFERENCES artifacts,
            PRIMARY KEY (run_id,object_id,part_index)
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE runner_parts")
    op.execute("DROP TABLE runner_manifests")
