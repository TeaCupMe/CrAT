"""One independently revocable Bearer token digest per Moodle instance."""

from alembic import op

revision = "0006_lms_keys"
down_revision = "0005_attempts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE lms_keys (
            instance_id uuid PRIMARY KEY,
            digest bytea UNIQUE NOT NULL CHECK (octet_length(digest)=32),
            issued_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE lms_keys")
