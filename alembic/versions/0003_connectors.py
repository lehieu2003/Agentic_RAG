"""Connectors, incremental item state and the sync job queue.

Revision ID: 0003_connectors
Revises: 0002_lineage
Create Date: 2026-12-16
"""

from alembic import op

revision = "0003_connectors"
down_revision = "0002_lineage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE connectors (
            id BIGSERIAL PRIMARY KEY,
            name TEXT NOT NULL CHECK (name ~ '^[a-z0-9-]{1,40}$'),
            kind TEXT NOT NULL CHECK (kind IN ('folder', 's3', 'web')),
            config JSONB NOT NULL DEFAULT '{}',   -- never holds secrets
            schedule_minutes INTEGER CHECK (schedule_minutes IS NULL OR schedule_minutes > 0),
            enabled BOOLEAN NOT NULL DEFAULT true,
            created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            last_synced_at TIMESTAMPTZ,
            deleted_at TIMESTAMPTZ                -- soft delete keeps jobs and lineage resolvable
        );
        CREATE UNIQUE INDEX uq_connectors_live_name ON connectors (name) WHERE deleted_at IS NULL;

        CREATE TABLE connector_items (
            connector_id BIGINT NOT NULL REFERENCES connectors (id),
            item_key TEXT NOT NULL,
            doc_name TEXT NOT NULL,
            fingerprint TEXT,                     -- of the last successfully ingested content
            attempted_fingerprint TEXT,           -- of the last attempt, success or not
            sha256 TEXT,
            status TEXT NOT NULL CHECK (status IN ('active', 'deleted', 'failed', 'unsupported')),
            last_error TEXT,
            first_seen_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            last_seen_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (connector_id, item_key)
        );
        -- One live owner per document. Rows of deleted items stay (history) and must not block a
        -- connector recreated under the same name from adopting the same doc_name again.
        CREATE UNIQUE INDEX uq_connector_items_live_doc ON connector_items (doc_name) WHERE status <> 'deleted';

        CREATE TABLE sync_jobs (
            id UUID PRIMARY KEY,                  -- also the OpenLineage run id of the sync
            connector_id BIGINT NOT NULL REFERENCES connectors (id),
            kind TEXT NOT NULL CHECK (kind IN ('sync', 'delete')),
            trigger TEXT NOT NULL CHECK (trigger IN ('schedule', 'manual')),
            retry_failed BOOLEAN NOT NULL DEFAULT false,
            status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'partial', 'failed')),
            queued_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            started_at TIMESTAMPTZ,
            finished_at TIMESTAMPTZ,
            heartbeat_at TIMESTAMPTZ,
            worker_id TEXT,
            counts JSONB NOT NULL DEFAULT '{}',
            error TEXT
        );
        -- At most one queued/running job per connector: makes enqueueing race-free.
        CREATE UNIQUE INDEX uq_sync_jobs_active ON sync_jobs (connector_id)
            WHERE status IN ('queued', 'running');
        CREATE INDEX idx_sync_jobs_queue ON sync_jobs (queued_at) WHERE status = 'queued';
        CREATE INDEX idx_sync_jobs_connector ON sync_jobs (connector_id, queued_at DESC);

        ALTER TABLE ingestion_runs ADD COLUMN sync_job_id UUID REFERENCES sync_jobs (id);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE ingestion_runs DROP COLUMN sync_job_id;
        DROP TABLE sync_jobs;
        DROP TABLE connector_items;
        DROP TABLE connectors;
        """
    )
