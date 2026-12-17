"""MCP tools map to the right API calls and return compact, safe text."""

import json

import httpx
import pytest
from mcp.client.client import Client

from src.mcp_server.api_client import ApiClient
from src.models import (
    ConnectorOut, DocumentVersion, FileSummary, IngestionQuality, LineageChunk, MessageLineage, SyncJob,
)
from src.mcp_server.tools import build_server

READ_TOOLS = {
    "search_documents", "ask", "list_documents", "get_document_versions",
    "get_lineage", "list_connectors", "get_sync_job",
}

JOB_ID = "11111111-1111-1111-1111-111111111111"


def _dump(model):
    """Serialise exactly like the API does, so fixtures cannot drift from the real response schema."""
    return model.model_dump(mode="json")


def _job(**kw):
    base = dict(id=JOB_ID, connector_id=7, kind="sync", trigger="manual", status="succeeded",
                counts={"added": 2, "unchanged": 0}, queued_at="2026-12-16T00:00:00Z")
    return SyncJob(**{**base, **kw})


CONNECTORS = [_dump(ConnectorOut(
    id=7, name="s3-docs", kind="s3", enabled=True, schedule_minutes=15,
    config={"bucket": "secret-bucket", "credentials_env": "S3"},
    created_at="2026-12-16T00:00:00Z", item_count=2, last_job=_job(),
))]


class Api:
    """Canned API behind an httpx MockTransport that records every request."""

    def __init__(self, routes=None):
        self.requests = []
        self.routes = routes or {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.requests.append({
            "method": request.method, "path": request.url.path, "json": body,
            "headers": request.headers, "raw": request.url.raw_path, "timeout": request.extensions.get("timeout", {}),
        })
        route = self.routes.get((request.method, request.url.path))
        if route is None:
            return httpx.Response(404, json={"detail": "Not Found"})
        if isinstance(route, Exception):
            raise route
        if isinstance(route, httpx.Response):
            return route
        return httpx.Response(200, json=route)

    def client(self, api_key=""):
        return ApiClient("http://api:8000", api_key=api_key, transport=httpx.MockTransport(self.handler))


def _text(result):
    return "\n".join(c.text for c in result.content if getattr(c, "type", "") == "text")


async def _call(api, tool, args=None, write=False, api_key=""):
    server = build_server(api.client(api_key=api_key), enable_write_tools=write)
    async with Client(server) as c:
        return await c.call_tool(tool, args or {})


async def _tool_names(write):
    async with Client(build_server(Api().client(), enable_write_tools=write)) as c:
        return {t.name for t in (await c.list_tools()).tools}


@pytest.mark.anyio
async def test_read_tools_listed_and_write_tool_absent_by_default():
    assert await _tool_names(False) == READ_TOOLS


@pytest.mark.anyio
async def test_write_tool_present_when_enabled():
    assert await _tool_names(True) == READ_TOOLS | {"sync_connector"}


@pytest.mark.anyio
async def test_search_documents_posts_query_and_formats_hits():
    long_text = "x" * 5000
    api = Api({("POST", "/api/v1/search"): {"hits": [
        {"doc_name": "a.pdf", "page_number": 1, "version": 1, "text": "ap suat 10 bar", "score": 0.9},
        {"doc_name": "b.pdf", "page_number": 4, "version": 2, "text": long_text, "score": 0.5},
    ]}})
    result = await _call(api, "search_documents", {"query": "q", "top_k": 3})
    assert not result.is_error
    assert api.requests[0]["method"] == "POST" and api.requests[0]["path"] == "/api/v1/search"
    assert api.requests[0]["json"] == {"query": "q", "top_k": 3}
    out = _text(result)
    assert "a.pdf" in out and "p.1" in out and "v1" in out and "10 bar" in out
    assert "x" * 1500 in out and "x" * 1501 not in out
    assert "truncated" in out


@pytest.mark.anyio
async def test_search_documents_reports_no_hits():
    api = Api({("POST", "/api/v1/search"): {"hits": []}})
    out = _text(await _call(api, "search_documents", {"query": "q"}))
    assert "no matching passages" in out.lower()


@pytest.mark.anyio
async def test_ask_uses_long_timeout_and_returns_ids():
    api = Api({("POST", "/api/v1/query"): {
        "answer": "Áp suất tối đa là 10 bar.",
        "citations": [{"doc_name": "a.pdf", "page_number": 2}],
        "abstained": False,
        "retrieved_chunks": [{"chunk": {"chunk_id": "c", "doc_name": "a.pdf", "page_number": 2,
                                        "text": "RAW-CHUNK-TEXT", "metadata": {}}, "score": 1.0}],
        "session_id": "sess-1", "message_id": "msg-1",
    }})
    result = await _call(api, "ask", {"question": "ap suat?"})
    req = api.requests[0]
    assert req["path"] == "/api/v1/query" and req["json"]["question"] == "ap suat?"
    assert req["timeout"]["read"] == 120
    out = _text(result)
    assert "10 bar" in out and "a.pdf p.2" in out
    assert "msg-1" in out and "sess-1" in out
    assert "RAW-CHUNK-TEXT" not in out


@pytest.mark.anyio
async def test_ask_passes_session_id():
    api = Api({("POST", "/api/v1/query"): {"answer": "ok", "citations": [], "abstained": False}})
    await _call(api, "ask", {"question": "q", "session_id": "s-9"})
    assert api.requests[0]["json"]["session_id"] == "s-9"


@pytest.mark.anyio
async def test_ask_reports_abstention():
    api = Api({("POST", "/api/v1/query"): {"answer": "Không đủ thông tin.", "citations": [],
                                           "abstained": True, "message_id": "m"}})
    out = _text(await _call(api, "ask", {"question": "q"}))
    assert "abstained" in out.lower()


@pytest.mark.anyio
async def test_other_tools_use_short_timeout():
    api = Api({("GET", "/api/v1/files"): []})
    await _call(api, "list_documents")
    assert api.requests[0]["timeout"]["read"] == 30


@pytest.mark.anyio
async def test_list_documents_shows_names_and_connector():
    api = Api({("GET", "/api/v1/files"): [
        _dump(FileSummary(filename="a.pdf", size_bytes=10, uploaded_at="t", file_type=".pdf")),
        _dump(FileSummary(filename="s3-docs__guide.md", size_bytes=5, uploaded_at="t", file_type=".md",
                          connector="s3-docs")),
    ]})
    out = _text(await _call(api, "list_documents"))
    assert "a.pdf" in out and "s3-docs__guide.md" in out and "s3-docs" in out


@pytest.mark.anyio
async def test_get_document_versions_encodes_name():
    def ver(v, status):
        return _dump(DocumentVersion(doc_name="tài liệu 1.pdf", version=v, sha256="x", size_bytes=1, status=status,
                                     pages=3, chunks=9, quality=IngestionQuality(), created_at=f"2026-12-0{v}"))
    api = Api({("GET", "/api/v1/documents/tài liệu 1.pdf/versions"): [ver(1, "superseded"), ver(2, "active")]})
    result = await _call(api, "get_document_versions", {"doc_name": "tài liệu 1.pdf"})
    assert not result.is_error, _text(result)
    assert b"%20" in api.requests[0]["raw"] and b"t%C3%A0i" in api.requests[0]["raw"]
    out = _text(result)
    assert "v1" in out and "superseded" in out and "v2" in out and "active" in out


@pytest.mark.anyio
async def test_list_connectors_never_shows_config():
    api = Api({("GET", "/api/v1/connectors"): CONNECTORS})
    out = _text(await _call(api, "list_connectors"))
    assert "s3-docs" in out and "[s3]" in out and "succeeded" in out and "every 15 min" in out
    assert "secret-bucket" not in out and "credentials_env" not in out


@pytest.mark.anyio
async def test_get_lineage_shows_chain():
    api = Api({("GET", "/api/v1/messages/msg-1/lineage"): _dump(MessageLineage(
        message_id="msg-1", session_id="s", created_at="t", answer="10 bar", lineage_available=True,
        chunks=[LineageChunk(rank=1, cited=True, chunk_id="c1", page_number=3, doc_name="a.pdf", doc_version=2,
                             ingestion_run_id="run-1", sync_job_id="job-9", connector="s3-docs", text="full text")],
    ))})
    out = _text(await _call(api, "get_lineage", {"message_id": "msg-1"}))
    assert "a.pdf" in out and "v2" in out and "p.3" in out
    assert "job-9" in out and "s3-docs" in out


@pytest.mark.anyio
async def test_get_sync_job_shows_status_and_counts():
    api = Api({("GET", f"/api/v1/sync-jobs/{JOB_ID}"): _dump(_job(status="failed", counts={"added": 1},
                                                                  error="listing failed"))})
    out = _text(await _call(api, "get_sync_job", {"job_id": JOB_ID}))
    assert "failed" in out and "listing failed" in out and "added" in out


@pytest.mark.anyio
async def test_sync_connector_resolves_name():
    api = Api({
        ("GET", "/api/v1/connectors"): CONNECTORS,
        ("POST", "/api/v1/connectors/7/sync"): httpx.Response(202, json=_dump(_job(status="queued"))),
    })
    out = _text(await _call(api, "sync_connector", {"name": "s3-docs"}, write=True))
    assert [(r["method"], r["path"]) for r in api.requests] == [
        ("GET", "/api/v1/connectors"), ("POST", "/api/v1/connectors/7/sync")]
    assert JOB_ID in out


@pytest.mark.anyio
async def test_sync_connector_unknown_name():
    api = Api({("GET", "/api/v1/connectors"): CONNECTORS})
    result = await _call(api, "sync_connector", {"name": "x"}, write=True)
    assert result.is_error
    assert "no connector named 'x'" in _text(result)
    assert all(r["method"] == "GET" for r in api.requests)


@pytest.mark.anyio
async def test_api_key_forwarded():
    api = Api({("GET", "/api/v1/files"): []})
    await _call(api, "list_documents", api_key="k")
    assert api.requests[0]["headers"]["x-api-key"] == "k"
    api2 = Api({("GET", "/api/v1/files"): []})
    await _call(api2, "list_documents")
    assert "x-api-key" not in api2.requests[0]["headers"]


@pytest.mark.anyio
@pytest.mark.parametrize("route, expected", [
    (httpx.Response(401, json={"detail": "x"}), "API rejected the API key"),
    (httpx.Response(404, json={"detail": "x"}), "not found"),
    (httpx.Response(429, json={"detail": "x"}), "rate limited"),
    (httpx.Response(500, text="boom"), "API error 500"),
    (httpx.Response(503, json={"detail": "RAG system not initialized."}), "API not ready yet (503), retry shortly"),
    (httpx.Response(422, json={"detail": [{"msg": "too long"}]}), "invalid input"),
    (httpx.ConnectError("refused"), "API unreachable at http://api:8000"),
    (httpx.ReadTimeout("slow"), "API timed out"),
])
async def test_api_errors_become_readable_tool_errors(route, expected):
    api = Api({("POST", "/api/v1/search"): route})
    result = await _call(api, "search_documents", {"query": "q"})
    assert result.is_error
    out = _text(result)
    assert expected in out
    assert "Traceback" not in out
