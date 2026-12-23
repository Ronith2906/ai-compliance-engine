"""Reviewers become users: every endpoint now needs a login.

Written by hand. Autogenerate would drop and recreate the table and lose every token.
Existing reviewers keep their token and roles, get no new permissions, and expire in 90 days.
Stop the service while this runs.

Revision ID: 0003
Revises: 0002
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def _rename(old: str, new: str) -> None:
    op.rename_table(old, new)
    op.execute(f"ALTER TABLE {new} RENAME CONSTRAINT {old}_pkey TO {new}_pkey")
    op.execute(f"ALTER TABLE {new} RENAME CONSTRAINT {old}_token_sha256_key TO {new}_token_sha256_key")
    op.execute(f"ALTER TRIGGER {old}_no_delete ON {new} RENAME TO {new}_no_delete")


def upgrade() -> None:
    _rename("reviewers", "users")
    op.add_column("users", sa.Column("kind", sa.String(10), nullable=False, server_default="person"))
    op.add_column("users", sa.Column("permissions", postgresql.JSONB(), nullable=False, server_default="[]"))
    op.add_column(
        "users",
        sa.Column(
            "token_expires_at", sa.DateTime(timezone=True), nullable=False,
            server_default=sa.text("now() + interval '90 days'"),
        ),
    )
    for column in ("kind", "permissions", "token_expires_at"):
        op.alter_column("users", column, server_default=None)
    op.create_check_constraint(
        "ck_users_kind", "users",
        "kind = 'person' OR (kind = 'system' AND roles = '[]'::jsonb AND permissions <@ '[\"upload\"]'::jsonb)",
    )

    op.add_column("documents", sa.Column("uploaded_by", sa.Uuid(), nullable=True))
    op.create_foreign_key("documents_uploaded_by_fkey", "documents", "users", ["uploaded_by"], ["id"])
    op.add_column("human_decisions", sa.Column("self_review_reason", sa.Text(), nullable=True))

    # Clearing or changing the uploader would let someone accept their own document.
    op.execute("""
        CREATE FUNCTION guard_uploader() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.uploaded_by IS DISTINCT FROM OLD.uploaded_by THEN
                RAISE EXCEPTION 'the uploader of a document cannot change';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER documents_guard_uploader BEFORE UPDATE ON documents
        FOR EACH ROW EXECUTE FUNCTION guard_uploader()
    """)
    op.execute("""
        CREATE FUNCTION guard_self_review() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.self_review_reason IS NOT NULL THEN
                    RAISE EXCEPTION 'a human decision must start as pending';
                END IF;
            ELSIF NEW.decision = 'accepted' AND NEW.self_review_reason IS NULL AND EXISTS (
                SELECT 1 FROM documents WHERE id = NEW.document_id AND uploaded_by = NEW.reviewer_id
            ) THEN
                RAISE EXCEPTION 'accepting your own upload needs a self_review_reason';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER human_decisions_guard_self_review BEFORE INSERT OR UPDATE ON human_decisions
        FOR EACH ROW EXECUTE FUNCTION guard_self_review()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER human_decisions_guard_self_review ON human_decisions")
    op.execute("DROP FUNCTION guard_self_review()")
    op.execute("DROP TRIGGER documents_guard_uploader ON documents")
    op.execute("DROP FUNCTION guard_uploader()")
    op.drop_column("human_decisions", "self_review_reason")
    op.drop_constraint("documents_uploaded_by_fkey", "documents", type_="foreignkey")
    op.drop_column("documents", "uploaded_by")
    # The earlier version ignores expiry, so expired tokens would start working again.
    op.execute("UPDATE users SET active = false WHERE token_expires_at <= now()")
    op.drop_constraint("ck_users_kind", "users")
    for column in ("token_expires_at", "permissions", "kind"):
        op.drop_column("users", column)
    _rename("users", "reviewers")
