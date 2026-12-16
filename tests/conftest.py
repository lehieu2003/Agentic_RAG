"""Pytest configuration and global environment fixtures."""

import os

# Ensure HuggingFace Hub doesn't attempt network calls in test runs
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

# Never touch the real chat history: the FastAPI lifespan creates the session store
# from settings, so every TestClient(app) would otherwise open data/chat_history.db.
import tempfile
_TEST_DB = os.path.join(tempfile.mkdtemp(prefix="rag_test_sessions_"), "chat_history.db")
os.environ["SESSION_DB_PATH"] = _TEST_DB

# Ensure unit tests use local embedded / in-memory mode rather than hitting external cloud
os.environ["QDRANT_URL"] = ""
os.environ["QDRANT_API_KEY"] = ""
os.environ["QDRANT_PATH"] = ":memory:"

# Keep tests fast and deterministic: use the small cached models instead of the
# production multilingual embedding/reranker pair.
os.environ["EMBEDDING_MODEL"] = "all-MiniLM-L6-v2"
os.environ["RERANKER_MODEL"] = "BAAI/bge-reranker-base"
os.environ["EMBEDDING_MAX_SEQ_LENGTH"] = "256"
os.environ["CHUNK_SIZE_TOKENS"] = "200"

from src.config import settings
settings.qdrant_url = ""
settings.qdrant_api_key = ""
settings.qdrant_path = ":memory:"
settings.session_db_path = _TEST_DB
settings.embedding_model = "all-MiniLM-L6-v2"
settings.reranker_model = "BAAI/bge-reranker-base"
settings.embedding_max_seq_length = 256
settings.chunk_size_tokens = 200


# Ensure unit tests do not make external LLM network calls
os.environ["GEMINI_API_KEY"] = ""
os.environ["OPENAI_API_KEY"] = ""





import pytest


@pytest.fixture(autouse=True)
def _isolated_document_registry(tmp_path, monkeypatch):
    """Give every test its own version registry so versions never leak between tests."""
    monkeypatch.setattr(settings, "document_registry_path", str(tmp_path / "document_registry.db"))


# --------------------------------------------------------------------------- #
# PostgreSQL: a fresh test database per run, migrated with Alembic, and every
# application table truncated between tests. Start it with
# `docker compose up -d postgres`.
# --------------------------------------------------------------------------- #
TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://rag:rag@localhost:5432/rag_test"
)
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
settings.database_url = TEST_DATABASE_URL


def _recreate_database(url: str) -> None:
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    params = conninfo_to_dict(url)
    dbname = params["dbname"]
    admin = make_conninfo(url, dbname="postgres")
    try:
        with psycopg.connect(admin, autocommit=True, connect_timeout=5) as conn:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(dbname)))
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
    except psycopg.OperationalError as e:
        pytest.exit(
            f"Postgres chưa chạy ({e.__class__.__name__}): docker compose up -d postgres",
            returncode=2,
        )


@pytest.fixture(scope="session")
def db_url() -> str:
    from src.storage.db import run_migrations

    _recreate_database(TEST_DATABASE_URL)
    run_migrations(TEST_DATABASE_URL)
    return TEST_DATABASE_URL


@pytest.fixture(scope="session")
def db_pool(db_url):
    from src.storage.db import create_pool

    pool = create_pool(db_url)
    yield pool
    pool.close()


@pytest.fixture(autouse=True)
def clean_db(db_pool):
    """Empty every application table (schema stays) before each test."""
    with db_pool.connection() as conn:
        tables = [
            r["tablename"]
            for r in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
                "AND tablename <> 'alembic_version'"
            ).fetchall()
        ]
        if tables:
            conn.execute("TRUNCATE " + ", ".join(f'"{t}"' for t in tables) + " RESTART IDENTITY CASCADE")
    yield
