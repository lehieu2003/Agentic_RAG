"""MCP tools over the RAG API. Output is compact plain text; config and secrets never appear."""

from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from src.mcp_server.api_client import ApiClient, ApiError

MAX_PASSAGE_CHARS = 1500
ASK_TIMEOUT = 120.0

INSTRUCTIONS = (
    "Tools over the user's indexed documents (PDF, DOCX, text, web pages, S3 objects). "
    "Prefer search_documents to read passages and reason yourself; use ask for the system's own "
    "cited answer, and get_lineage with its message_id to see where it came from."
)


def _cut(text: str) -> str:
    text = (text or "").strip()
    if len(text) <= MAX_PASSAGE_CHARS:
        return text
    return text[:MAX_PASSAGE_CHARS] + f" … [truncated, {len(text) - MAX_PASSAGE_CHARS} more chars]"


def _ver(v: Any) -> str:
    return f" (v{v})" if v is not None else ""


def _counts(counts: Optional[Dict[str, int]]) -> str:
    return ", ".join(f"{k} {v}" for k, v in (counts or {}).items()) or "-"


def _guard(fn: Callable[[], str]) -> str:
    try:
        return fn()
    except ApiError as e:
        raise ToolError(str(e)) from None


def build_server(client: ApiClient, enable_write_tools: bool) -> MCPServer:
    """An MCP server whose tools call ``client``; ``sync_connector`` only when write tools are enabled."""
    server = MCPServer("agentic-rag", instructions=INSTRUCTIONS)

    @server.tool()
    def search_documents(query: str, top_k: int = 5) -> str:
        """Find the passages most relevant to a query (hybrid search + rerank, no LLM). Returns document, page, version and text."""
        def run() -> str:
            hits = client.post("/search", {"query": query, "top_k": top_k})["hits"]
            if not hits:
                return "No matching passages in the indexed documents."
            parts = [
                f"[{i}] {h['doc_name']} p.{h['page_number']}{_ver(h.get('version'))} · score {h['score']:.3f}\n{_cut(h['text'])}"
                for i, h in enumerate(hits, 1)
            ]
            return "\n\n".join(parts)
        return _guard(run)

    @server.tool()
    def ask(question: str, session_id: Optional[str] = None) -> str:
        """Ask the RAG assistant; returns a cited answer, or an abstention when evidence is insufficient. Pass session_id for follow-ups."""
        def run() -> str:
            body: Dict[str, Any] = {"question": question}
            if session_id:
                body["session_id"] = session_id
            r = client.post("/query", body, timeout=ASK_TIMEOUT)
            lines = [r.get("answer", "").strip()]
            if r.get("abstained"):
                lines.append("(abstained: the documents do not contain enough evidence)")
            cites = [f"{c['doc_name']} p.{c['page_number']}" for c in r.get("citations") or []]
            if cites:
                lines.append("Citations: " + "; ".join(cites))
            lines.append(f"message_id: {r.get('message_id') or '-'} · session_id: {r.get('session_id') or '-'}")
            return "\n".join(lines)
        return _guard(run)

    @server.tool()
    def list_documents() -> str:
        """List indexed documents with their type and, for synced ones, the connector that manages them."""
        def run() -> str:
            files: List[Dict[str, Any]] = client.get("/files")
            if not files:
                return "No documents indexed yet."
            return "\n".join(
                f"- {f['filename']} ({f.get('file_type', '?')}"
                + (f", connector {f['connector']}" if f.get("connector") else ", uploaded")
                + ")"
                for f in files
            )
        return _guard(run)

    @server.tool()
    def get_document_versions(doc_name: str) -> str:
        """List the stored versions of one document with status and creation time."""
        def run() -> str:
            versions = client.get(f"/documents/{quote(doc_name, safe='')}/versions")
            if not versions:
                return f"No versions recorded for '{doc_name}'."
            return "\n".join(
                f"- v{v['version']}: {v['status']}, created {v.get('created_at', '?')}"
                + (f", {v['pages']} pages / {v['chunks']} chunks" if "pages" in v and "chunks" in v else "")
                for v in versions
            )
        return _guard(run)

    @server.tool()
    def get_lineage(message_id: str) -> str:
        """Trace an answer (message_id from ask) to the chunks, document versions, ingestion runs and sync jobs it used."""
        def run() -> str:
            lin = client.get(f"/messages/{quote(message_id, safe='')}/lineage")
            if not lin.get("lineage_available"):
                return "No lineage recorded for this answer (it predates lineage tracking)."
            lines = [f"Answer: {_cut(lin.get('answer', ''))}", "Sources:"]
            for c in lin.get("chunks") or []:
                origin = []
                if c.get("ingestion_run_id"):
                    origin.append(f"ingestion run {c['ingestion_run_id']}")
                if c.get("connector"):
                    origin.append(f"connector {c['connector']}")
                if c.get("sync_job_id"):
                    origin.append(f"sync job {c['sync_job_id']}")
                lines.append(
                    f"  #{c['rank']}{' (cited)' if c.get('cited') else ''} {c['doc_name']} p.{c['page_number']}"
                    f"{_ver(c.get('doc_version'))}" + (f" ← {', '.join(origin)}" if origin else "")
                )
            return "\n".join(lines)
        return _guard(run)

    @server.tool()
    def list_connectors() -> str:
        """List data-source connectors (folder, S3, web) with schedule and last sync result."""
        def run() -> str:
            connectors = client.get("/connectors")
            if not connectors:
                return "No connectors configured."
            lines = []
            for c in connectors:
                sched = f"every {c['schedule_minutes']} min" if c.get("schedule_minutes") else "manual"
                job = c.get("last_job")
                last = f"last job {job['status']} ({_counts(job.get('counts'))}), id {job['id']}" if job else "never synced"
                state = "enabled" if c.get("enabled") else "disabled"
                lines.append(f"- {c['name']} [{c['kind']}] {state}, {sched}; {last}")
            return "\n".join(lines)
        return _guard(run)

    @server.tool()
    def get_sync_job(job_id: str) -> str:
        """Show the status, item counts and error of one sync job."""
        def run() -> str:
            j = client.get(f"/sync-jobs/{quote(job_id, safe='')}")
            out = f"Job {j['id']}: {j['status']} ({j.get('kind', 'sync')}, {j.get('trigger', '?')}); counts: {_counts(j.get('counts'))}"
            if j.get("error"):
                out += f"\nError: {j['error']}"
            return out
        return _guard(run)

    if enable_write_tools:
        @server.tool()
        def sync_connector(name: str) -> str:
            """Queue a sync for the connector with this name; returns the job id to poll with get_sync_job."""
            def run() -> str:
                match = next((c for c in client.get("/connectors") if c["name"] == name), None)
                if match is None:
                    raise ApiError(f"no connector named '{name}'")
                job = client.post(f"/connectors/{match['id']}/sync")
                return f"Queued sync job {job['id']} for '{name}' (status {job.get('status', 'queued')})."
            return _guard(run)

    return server
