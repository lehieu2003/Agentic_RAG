"""Data lineage: sources, ingestion runs, chunk records and answer retrievals.

Lets every answer be traced back answer -> chunk -> document version -> source
file, and every document version forward to the answers that used it.

Revision ID: 0002_lineage
Revises: 0001_initial
Create Date: 2026-12-16
"""

from alembic import op

revision = "0002_lineage"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE sources (
            id BIGSERIAL PRIMARY KEY,
            source_type TEXT NOT NULL,          -- 'upload' (later: 'web', 'minio')
            uri TEXT NOT NULL,                  -- immutable copy of the ingested bytes
            original_name TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            UNIQUE (source_type, uri)
        );

        CREATE TABLE ingestion_runs (
            id UUID PRIMARY KEY,                -- also the OpenLineage runId
            source_id BIGINT REFERENCES sources (id),
            doc_name TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'failed', 'skipped')),
            started_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            finished_at TIMESTAMPTZ,
            error TEXT,
            document_version_id BIGINT REFERENCES document_versions (id)
        );
        CREATE INDEX idx_runs_doc ON ingestion_runs (doc_name, started_at);

        -- Old messages have no recorded lineage; distinguishes them from
        -- answers that legitimately used zero chunks.
        ALTER TABLE messages ADD COLUMN lineage_recorded BOOLEAN NOT NULL DEFAULT false;

        ALTER TABLE document_versions ADD COLUMN source_id BIGINT REFERENCES sources (id);
        ALTER TABLE document_versions ADD COLUMN ingestion_run_id UUID REFERENCES ingestion_runs (id);

        -- System of record for chunk text: survives the version's removal from Qdrant.
        CREATE TABLE chunks (
            id BIGSERIAL PRIMARY KEY,
            document_version_id BIGINT NOT NULL REFERENCES document_versions (id),
            chunk_id TEXT NOT NULL,             -- not unique across versions
            page_number INTEGER NOT NULL,
            chunk_index INTEGER NOT NULL,
            text TEXT NOT NULL,
            token_count INTEGER,
            UNIQUE (document_version_id, chunk_id)
        );

        CREATE TABLE answer_retrievals (
            message_id TEXT NOT NULL REFERENCES messages (id) ON DELETE CASCADE,
            rank INTEGER NOT NULL,
            chunk_row_id BIGINT REFERENCES chunks (id),   -- NULL when not resolvable
            chunk_id TEXT NOT NULL,
            doc_name TEXT NOT NULL,
            doc_version INTEGER,
            page_number INTEGER NOT NULL,
            score DOUBLE PRECISION,
            cited BOOLEAN NOT NULL,
            PRIMARY KEY (message_id, rank)
        );
        CREATE INDEX idx_answer_retrievals_chunk ON answer_retrievals (chunk_row_id);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE IF EXISTS answer_retrievals;
        DROP TABLE IF EXISTS chunks;
        ALTER TABLE document_versions DROP COLUMN IF EXISTS ingestion_run_id;
        ALTER TABLE document_versions DROP COLUMN IF EXISTS source_id;
        ALTER TABLE messages DROP COLUMN IF EXISTS lineage_recorded;
        DROP TABLE IF EXISTS ingestion_runs;
        DROP TABLE IF EXISTS sources;
        """
    )
