"""Match uploads of the same document by its text, even after the text is blanked.

Existing documents are filled in from the evidence log, which recorded the hash.

Revision ID: 0004
Revises: 0003
"""
import sqlalchemy as sa

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("documents", sa.Column("text_sha256", sa.String(64), nullable=True))
    op.create_index("ix_documents_text_sha256", "documents", ["text_sha256"])
    op.execute("""
        UPDATE documents d SET text_sha256 = e.payload->>'text_sha256' FROM evidence_entries e
        WHERE e.document_id = d.id AND e.event_type = 'text_extracted' AND (e.payload->>'characters')::int > 0
    """)


def downgrade() -> None:
    op.drop_index("ix_documents_text_sha256", "documents")
    op.drop_column("documents", "text_sha256")
