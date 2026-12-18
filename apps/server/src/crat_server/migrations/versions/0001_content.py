"""Revisioned drafts, immutable versions and binary object metadata."""

from alembic import op

revision = "0001_content"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE content_items (
            id uuid PRIMARY KEY,
            kind text NOT NULL CHECK (kind IN (
                'scenario', 'rubric', 'hardware_profile', 'hardware_requirements', 'check'
            )),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            UNIQUE (id, kind)
        )
    """)
    op.execute("""
        CREATE TABLE drafts (
            item_id uuid PRIMARY KEY REFERENCES content_items(id),
            revision bigint NOT NULL CHECK (revision > 0),
            source_yaml text NOT NULL,
            updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("""
        CREATE TABLE published_versions (
            id uuid PRIMARY KEY,
            item_id uuid NOT NULL,
            kind text NOT NULL,
            version_number bigint NOT NULL CHECK (version_number > 0),
            draft_revision bigint NOT NULL CHECK (draft_revision > 0),
            schema_version text NOT NULL,
            source_yaml text NOT NULL,
            document_jsonb jsonb NOT NULL CHECK (jsonb_typeof(document_jsonb) = 'object'),
            sha256 text NOT NULL CHECK (
                sha256 = encode(sha256(convert_to(source_yaml, 'UTF8')), 'hex')
            ),
            published_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            comment text NOT NULL DEFAULT '',
            scenario_version_id uuid REFERENCES published_versions(id),
            rubric_version_id uuid REFERENCES published_versions(id),
            requirements_version_id uuid REFERENCES published_versions(id),
            FOREIGN KEY (item_id, kind) REFERENCES content_items(id, kind),
            UNIQUE (item_id, version_number),
            UNIQUE (item_id, draft_revision),
            CHECK ((document_jsonb ->> 'kind') IS NOT DISTINCT FROM kind),
            CHECK ((document_jsonb ->> 'schema_version') IS NOT DISTINCT FROM schema_version),
            CHECK (
                num_nonnulls(scenario_version_id, rubric_version_id, requirements_version_id)
                = CASE WHEN kind = 'check' THEN 3 ELSE 0 END
            )
        )
    """)
    op.execute("""
        CREATE FUNCTION reject_version_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Published versions are immutable' USING ERRCODE = '23514';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER immutable_versions
        BEFORE UPDATE OR DELETE OR TRUNCATE ON published_versions
        FOR EACH STATEMENT EXECUTE FUNCTION reject_version_change()
    """)
    op.execute("""
        CREATE TABLE artifacts (
            object_id uuid PRIMARY KEY,
            size_bytes bigint NOT NULL CHECK (size_bytes BETWEEN 0 AND 9007199254740991),
            sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            deleted_at timestamptz
        )
    """)
    op.execute("CREATE INDEX artifacts_sha256_idx ON artifacts(sha256) WHERE deleted_at IS NULL")


def downgrade() -> None:
    op.execute("DROP TABLE artifacts")
    op.execute("DROP TABLE published_versions")
    op.execute("DROP FUNCTION reject_version_change()")
    op.execute("DROP TABLE drafts")
    op.execute("DROP TABLE content_items")
