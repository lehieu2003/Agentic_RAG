"""Session-level persistence operations for :class:`SessionStore`."""

from typing import Any, Dict, List, Optional
import uuid

from src.storage.db import iso_z


def _session_row(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": str(row["id"]),
        "title": str(row["title"]),
        "created_at": iso_z(row["created_at"]),
        "updated_at": iso_z(row["updated_at"]),
    }


class SessionQueriesMixin:
    """Create, read, and delete chat session rows."""

    def create_session(
        self, session_id: Optional[str] = None, title: Optional[str] = None
    ) -> str:
        """Create a new chat session or update title if existing.

        Args:
            session_id: Optional explicit session ID (UUID string generated if None).
            title: Title of session (defaults to 'Cuộc trò chuyện mới').

        Returns:
            The session ID string.
        """
        sid = session_id or str(uuid.uuid4())
        session_title = title or "Cuộc trò chuyện mới"

        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO sessions (id, title, created_at, updated_at)
                VALUES (%s, %s, clock_timestamp(), clock_timestamp())
                ON CONFLICT (id) DO UPDATE SET
                    title = excluded.title,
                    updated_at = clock_timestamp()
                """,
                (sid, session_title),
            )
        return sid

    def get_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Retrieve a session's metadata by ID, or None if not found."""
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT id, title, created_at, updated_at FROM sessions WHERE id = %s",
                (session_id,),
            ).fetchone()
        return _session_row(row) if row else None

    def list_sessions(self, limit: int = 50) -> List[Dict[str, Any]]:
        """List recent chat sessions ordered by updated_at DESC."""
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT id, title, created_at, updated_at
                FROM sessions
                ORDER BY updated_at DESC, seq DESC
                LIMIT %s
                """,
                (limit,),
            ).fetchall()
        return [_session_row(r) for r in rows]

    def delete_session(self, session_id: str) -> bool:
        """Delete a session and its messages; True if it existed."""
        with self._get_connection() as conn:
            cur = conn.execute("DELETE FROM sessions WHERE id = %s", (session_id,))
            return cur.rowcount > 0

    def delete_all_sessions(self) -> int:
        """Delete all sessions and their messages; returns the number deleted."""
        with self._get_connection() as conn:
            return conn.execute("DELETE FROM sessions").rowcount

    def delete_sessions(self, session_ids: List[str]) -> int:
        """Delete the given sessions and their messages; returns the number deleted."""
        if not session_ids:
            return 0
        with self._get_connection() as conn:
            cur = conn.execute("DELETE FROM sessions WHERE id = ANY(%s)", (list(session_ids),))
            return cur.rowcount
