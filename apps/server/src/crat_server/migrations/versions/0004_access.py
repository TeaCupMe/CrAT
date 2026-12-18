"""Local staff accounts, expiring sessions and laboratory roles."""

from alembic import op

revision = "0004_access"
down_revision = "0003_jobs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE staff_users (
            id uuid PRIMARY KEY,
            username text UNIQUE NOT NULL,
            name text NOT NULL,
            password_hash text NOT NULL,
            can_create_laboratory boolean NOT NULL DEFAULT false
        )
    """)
    op.execute("""
        CREATE TABLE staff_sessions (
            digest bytea PRIMARY KEY,
            user_id uuid REFERENCES staff_users,
            expires_at timestamptz NOT NULL
        )
    """)
    op.execute("CREATE INDEX session_expiry ON staff_sessions(expires_at)")
    op.execute("CREATE INDEX sessions_by_user ON staff_sessions(user_id)")
    op.execute("""
        CREATE TABLE login_limits (
            bucket bytea PRIMARY KEY,
            expires_at timestamptz NOT NULL,
            attempts bigint NOT NULL
        )
    """)
    op.execute("CREATE INDEX login_expiry ON login_limits(expires_at)")
    op.execute("""
        CREATE TABLE laboratories (
            id uuid PRIMARY KEY,
            name text NOT NULL,
            revision bigint NOT NULL DEFAULT 1 CHECK (revision>0),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("""
        INSERT INTO laboratories(id,name)
        VALUES ('00000000-0000-4000-8000-000000000001','Основная лаборатория')
    """)
    op.execute("""
        CREATE TABLE lab_members (
            lab_id uuid REFERENCES laboratories,
            staff_id uuid REFERENCES staff_users,
            roles text[] NOT NULL CHECK (roles <@ ARRAY['teacher','engineer','admin']),
            revision bigint NOT NULL DEFAULT 1 CHECK (revision>0),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY(lab_id,staff_id)
        )
    """)
    op.execute("""
        CREATE TABLE staff_audit (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            actor_id uuid NOT NULL REFERENCES staff_users,
            lab_id uuid NOT NULL REFERENCES laboratories,
            action text NOT NULL,
            object_id uuid NOT NULL,
            reason text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)


def downgrade() -> None:
    for table in (
        "staff_audit",
        "lab_members",
        "laboratories",
        "login_limits",
        "staff_sessions",
        "staff_users",
    ):
        op.execute(f"DROP TABLE {table}")
