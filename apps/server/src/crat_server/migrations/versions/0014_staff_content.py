"""K5 ownership and visibility. Unscoped service documents stay inaccessible."""

from alembic import op

revision = "0014_staff_content"
down_revision = "0013_grade_approvals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE staff_content (
            item_id uuid PRIMARY KEY REFERENCES content_items,
            lab_id uuid NOT NULL REFERENCES laboratories,
            author_id uuid NOT NULL REFERENCES staff_users,
            name text NOT NULL CHECK (btrim(name)<>''),
            visibility text NOT NULL CHECK (visibility IN ('PRIVATE','LABORATORY','GLOBAL'))
        )
    """)
    op.execute("CREATE INDEX staff_content_lab ON staff_content(lab_id,visibility)")


def downgrade() -> None:
    op.execute("DROP TABLE staff_content")
