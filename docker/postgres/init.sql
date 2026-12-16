-- Runs once, on the first start of an empty Postgres volume.
-- The application database `rag` is created from POSTGRES_DB.
CREATE DATABASE rag_test OWNER rag;

-- Marquez (OpenLineage UI, compose profile `lineage`) keeps its own database.
CREATE USER marquez WITH PASSWORD 'marquez';
CREATE DATABASE marquez OWNER marquez;
