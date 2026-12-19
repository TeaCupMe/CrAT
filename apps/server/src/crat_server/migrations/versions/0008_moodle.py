"""Moodle teacher links, authorized publications, binding receipts and public grades."""

from alembic import op

revision = "0008_moodle"
down_revision = "0007_firmware_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE lms_results (
            attempt_id uuid REFERENCES attempts,
            revision bigint CHECK (revision > 0),
            grade jsonb NOT NULL,
            report jsonb NOT NULL,
            feedback text,
            resolution_id uuid UNIQUE,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            acknowledged_at timestamptz,
            conflict_id uuid UNIQUE,
            conflict jsonb,
            PRIMARY KEY (attempt_id, revision),
            CHECK ((conflict_id IS NULL) = (conflict IS NULL)),
            CHECK ((grade->>'revision')::bigint = revision),
            CHECK ((report->>'revision')::bigint = revision),
            CHECK ((report->>'attempt_id')::uuid = attempt_id)
        )
    """)
    op.execute("""
        CREATE TABLE lms_checks (
            check_version_id uuid PRIMARY KEY REFERENCES published_versions,
            lab_id uuid NOT NULL REFERENCES laboratories,
            name text NOT NULL,
            report_mode text NOT NULL DEFAULT 'minimal'
                CHECK (report_mode IN ('minimal','educational')),
            public_criteria text[] NOT NULL DEFAULT '{}'
        )
    """)
    op.execute("""
        CREATE TABLE lms_link_codes (
            digest bytea PRIMARY KEY CHECK (octet_length(digest)=32),
            instance_id uuid NOT NULL REFERENCES lms_keys ON DELETE CASCADE,
            staff_id uuid NOT NULL REFERENCES staff_users,
            expires_at timestamptz NOT NULL,
            UNIQUE (instance_id, staff_id)
        )
    """)
    op.execute("""
        CREATE TABLE lms_teacher_links (
            id uuid PRIMARY KEY,
            instance_id uuid NOT NULL,
            teacher_id text NOT NULL,
            staff_id uuid NOT NULL REFERENCES staff_users,
            UNIQUE (instance_id,teacher_id),
            UNIQUE (instance_id,staff_id)
        )
    """)
    op.execute("""
        CREATE TABLE lms_binding_requests (
            instance_id uuid,
            request_id uuid,
            request jsonb NOT NULL,
            binding_id uuid NOT NULL,
            PRIMARY KEY (instance_id,request_id),
            FOREIGN KEY (instance_id,binding_id) REFERENCES assignment_bindings
        )
    """)
    op.execute("""
        CREATE TABLE lms_current_bindings (
            instance_id uuid,
            assignment_id text,
            binding_id uuid NOT NULL,
            PRIMARY KEY (instance_id,assignment_id),
            FOREIGN KEY (instance_id,binding_id) REFERENCES assignment_bindings
        )
    """)


def downgrade() -> None:
    for table in (
        "lms_current_bindings",
        "lms_binding_requests",
        "lms_teacher_links",
        "lms_link_codes",
        "lms_checks",
        "lms_results",
    ):
        op.execute(f"DROP TABLE {table}")
