"""Initial schema: chat sessions, messages and the document version registry.

Equivalent to the former SQLite schema, with native types: TIMESTAMPTZ for
time, JSONB for citations / reasoning steps / quality metrics.

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-16
"""

from alembic import op

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            seq BIGSERIAL NOT NULL,  -- insertion order, tie-break for equal timestamps
            title TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );

        CREATE TABLE messages (
            id TEXT PRIMARY KEY,
            seq BIGSERIAL NOT NULL,  -- insertion order, tie-break for equal timestamps
            session_id TEXT NOT NULL REFERENCES sessions (id) ON DELETE CASCADE,
            role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
            content TEXT NOT NULL,
            standalone_question TEXT,
            citations JSONB,
            reasoning_steps JSONB,
            created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
        );
        CREATE INDEX idx_messages_session_id ON messages (session_id, created_at, seq);
        CREATE INDEX idx_sessions_updated_at ON sessions (updated_at DESC);

        CREATE TABLE document_versions (
            id BIGSERIAL PRIMARY KEY,
            doc_name TEXT NOT NULL,
            version INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            size_bytes BIGINT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('active', 'superseded', 'deleted')),
            pages INTEGER NOT NULL,
            chunks INTEGER NOT NULL,
            quality JSONB NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            UNIQUE (doc_name, version)
        );
        CREATE INDEX idx_docver_sha ON document_versions (sha256, status);
        CREATE INDEX idx_docver_name ON document_versions (doc_name, status);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE IF EXISTS document_versions;
        DROP TABLE IF EXISTS messages;
        DROP TABLE IF EXISTS sessions;
        """
    )
