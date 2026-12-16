"""Message persistence operations for :class:`SessionStore`."""

from typing import Any, Dict, List, Optional
import unicodedata
import uuid

from psycopg.types.json import Jsonb

from src.models import AnswerRetrieval
from src.storage.db import iso_z

_MESSAGE_COLUMNS = (
    "id, session_id, role, content, standalone_question, citations, reasoning_steps, created_at, seq"
)


def _serialize_citations(citations: List[Any]) -> List[Any]:
    out = []
    for c in citations:
        if hasattr(c, "model_dump"):
            out.append(c.model_dump())
        elif hasattr(c, "dict"):
            out.append(c.dict())
        else:
            out.append(c)
    return out


class MessageQueriesMixin:
    """Append and read conversation messages for a session."""

    def add_message(
        self,
        session_id: str,
        role: str,
        content: str,
        standalone_question: Optional[str] = None,
        citations: Optional[List[Dict[str, Any]]] = None,
        reasoning_steps: Optional[List[str]] = None,
        retrievals: Optional[List[AnswerRetrieval]] = None,
    ) -> str:
        """Add a message to a session history and update session's updated_at.

        Args:
            session_id: Target session ID (auto-created if unknown).
            role: 'user' or 'assistant'.
            content: Text content of message.
            standalone_question: Optional rewritten standalone query.
            citations: Optional list of citation dictionaries or models.
            reasoning_steps: Optional list of intermediate reasoning step strings.
            retrievals: Chunks the answer was built from. When given (even
                empty) they are stored as lineage in the same transaction and
                the message is flagged ``lineage_recorded``.

        Returns:
            Generated message ID.
        """
        if role not in ("user", "assistant"):
            raise ValueError(f"Invalid role '{role}'. Must be 'user' or 'assistant'.")

        msg_id = str(uuid.uuid4())
        citations_json = Jsonb(_serialize_citations(citations)) if citations is not None else None
        steps_json = Jsonb(list(reasoning_steps)) if reasoning_steps is not None else None
        default_title = (content[:40].strip() if content else "") or "Cuộc trò chuyện mới"

        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO sessions (id, title, created_at, updated_at)
                VALUES (%s, %s, clock_timestamp(), clock_timestamp())
                ON CONFLICT (id) DO NOTHING
                """,
                (session_id, default_title),
            )
            conn.execute(
                """
                INSERT INTO messages (id, session_id, role, content, standalone_question,
                                      citations, reasoning_steps, lineage_recorded, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, clock_timestamp())
                """,
                (msg_id, session_id, role, content, standalone_question, citations_json, steps_json,
                 retrievals is not None),
            )
            if retrievals:
                with conn.cursor() as cur:
                    cur.executemany(
                        """
                        INSERT INTO answer_retrievals (message_id, rank, chunk_row_id, chunk_id, doc_name,
                                                       doc_version, page_number, score, cited)
                        VALUES (%(message_id)s, %(rank)s,
                                (SELECT c.id FROM chunks c
                                 JOIN document_versions dv ON dv.id = c.document_version_id
                                 WHERE dv.doc_name = %(doc_name)s AND dv.version = %(doc_version)s
                                   AND c.chunk_id = %(chunk_id)s),
                                %(chunk_id)s, %(doc_name)s, %(doc_version)s, %(page_number)s,
                                %(score)s, %(cited)s)
                        """,
                        [
                            {**r.model_dump(), "message_id": msg_id,
                             "doc_name": unicodedata.normalize("NFC", r.doc_name)}
                            for r in retrievals
                        ],
                    )
            conn.execute(
                "UPDATE sessions SET updated_at = clock_timestamp() WHERE id = %s",
                (session_id,),
            )
        return msg_id

    def get_recent_messages(
        self, session_id: str, limit: Optional[int] = 10
    ) -> List[Dict[str, Any]]:
        """Retrieve recent messages for a session in chronological order (ASC).

        Args:
            session_id: Session ID to retrieve messages for.
            limit: Maximum messages to retrieve. If None or <= 0, returns all messages.
        """
        with self._get_connection() as conn:
            if limit is not None and limit > 0:
                rows = conn.execute(
                    f"""
                    SELECT * FROM (
                        SELECT {_MESSAGE_COLUMNS} FROM messages
                        WHERE session_id = %s
                        ORDER BY created_at DESC, seq DESC
                        LIMIT %s
                    ) recent
                    ORDER BY created_at ASC, seq ASC
                    """,
                    (session_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""
                    SELECT {_MESSAGE_COLUMNS} FROM messages
                    WHERE session_id = %s
                    ORDER BY created_at ASC, seq ASC
                    """,
                    (session_id,),
                ).fetchall()

        return [
            {
                "id": str(row["id"]),
                "session_id": str(row["session_id"]),
                "role": str(row["role"]),
                "content": str(row["content"]),
                "standalone_question": row["standalone_question"],
                "citations": row["citations"],
                "reasoning_steps": row["reasoning_steps"],
                "created_at": iso_z(row["created_at"]),
            }
            for row in rows
        ]

    def get_messages(self, session_id: str) -> List[Dict[str, Any]]:
        """Retrieve all messages for a session in chronological order (ASC)."""
        return self.get_recent_messages(session_id, limit=None)
