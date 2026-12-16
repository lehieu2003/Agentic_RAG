"""Persistent PostgreSQL Session Store for Multi-Turn Conversation Memory.

Connection management lives here; the session and message queries are
provided by :class:`SessionQueriesMixin` and :class:`MessageQueriesMixin`.
The schema is owned by Alembic (``alembic/versions``).
"""

from contextlib import contextmanager
from typing import Generator

import psycopg
from psycopg_pool import ConnectionPool

from src.storage.message_queries import MessageQueriesMixin
from src.storage.session_queries import SessionQueriesMixin


class SessionStore(SessionQueriesMixin, MessageQueriesMixin):
    """Manages chat sessions and conversation history in PostgreSQL."""

    def __init__(self, pool: ConnectionPool) -> None:
        """Use the shared application connection pool.

        Args:
            pool: Open pool created by :func:`src.storage.db.create_pool`.
        """
        if not isinstance(pool, ConnectionPool):
            raise TypeError("SessionStore needs a psycopg_pool.ConnectionPool")
        self._pool = pool

    @contextmanager
    def _get_connection(self) -> Generator[psycopg.Connection, None, None]:
        """One transaction: committed on success, rolled back on error."""
        with self._pool.connection() as conn:
            yield conn
