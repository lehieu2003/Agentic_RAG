"""PostgreSQL connection pool and Alembic migration helpers.

One :class:`psycopg_pool.ConnectionPool` is created per process (in the
FastAPI lifespan) and shared by every store. Rows come back as dicts.
"""

from datetime import datetime, timezone
from pathlib import Path

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

_REPO_ROOT = Path(__file__).resolve().parents[2]


def create_pool(database_url: str, min_size: int = 1, max_size: int = 10) -> ConnectionPool:
    """Open a connection pool whose connections return rows as dicts."""
    return ConnectionPool(
        database_url,
        min_size=min_size,
        max_size=max_size,
        kwargs={"row_factory": dict_row},
        open=True,
    )


def _alembic_config(database_url: str):
    from alembic.config import Config

    cfg = Config(str(_REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_REPO_ROOT / "alembic"))
    # ConfigParser interpolates "%": escape it (URL-encoded passwords).
    cfg.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    # Called from the app/tests: keep their logging configuration intact.
    cfg.attributes["skip_logging"] = True
    return cfg


def run_migrations(database_url: str, revision: str = "head") -> None:
    """Upgrade the database schema to ``revision``."""
    from alembic import command

    command.upgrade(_alembic_config(database_url), revision)


def downgrade(database_url: str, revision: str = "base") -> None:
    """Downgrade the database schema to ``revision``."""
    from alembic import command

    command.downgrade(_alembic_config(database_url), revision)


def iso_z(dt: datetime) -> str:
    """Format a timestamp as ``YYYY-MM-DDTHH:MM:SSZ`` in UTC (session/message API format)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
