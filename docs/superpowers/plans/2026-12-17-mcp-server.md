# MCP Server Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Expose the RAG system to Claude Code through an MCP server running as its own compose service.

**Architecture:** The API gains a retrieval-only `POST /api/v1/search`. A new package `src/mcp_server/` builds an
`MCPServer` (mcp SDK 2.x) whose tools call the API over httpx. It is served over streamable HTTP on port 8765
behind an optional bearer token, published on 127.0.0.1 only.

**Tech Stack:** Python 3.12, FastAPI, httpx, `mcp` 2.3 (`from mcp.server.mcpserver import MCPServer`,
`from mcp.client.client import Client`), pytest + pytest-asyncio / anyio, Docker Compose.

**Spec:** `docs/superpowers/specs/2026-12-17-mcp-server-design.md`

## Global Constraints

- Dependency: `mcp>=2.3,<3` in `pyproject.toml` `dependencies`. The SDK v2 API: `FastMCP` is now `MCPServer`.
- MCP listens on `0.0.0.0:8765`, path `/mcp`; compose publishes `127.0.0.1:8765:8765` only.
- `API_BASE_URL` default `http://api:8000`; API paths are under `/api/v1`. Forward `API_KEY` as `X-API-Key` when non-empty.
- Timeouts: `ask` 120 s; every other call 30 s.
- `sync_connector` is registered only when `MCP_ENABLE_WRITE_TOOLS=true` (default false).
- `MCP_AUTH_TOKEN`: when non-empty, every MCP HTTP request must carry `Authorization: Bearer <token>`, else 401.
- Tool output never contains connector `config`, secrets, or stack traces. Passage text is cut at 1,500 characters.
- `/search` body: `query` 1..2000 chars, `top_k` int default 5, range 1..20.
- Tests run with `PYTHONPATH=$PWD ../../../.venv/bin/python -m pytest -q -p no:cacheprovider`, lint with
  `../../../.venv/bin/ruff check src tests scripts alembic`.

## Review Focus

1. The API is down or returns 5xx/429/404, so the tool returns one readable error line and the server keeps serving (tested in Task 2).
2. `ask` runs longer than 30 s, so it must use the 120 s timeout and not the default (tested in Task 2).
3. A very long chunk is truncated to 1,500 chars with a marker, so it never floods the client's context (tested in Task 2).
4. `sync_connector` with an unknown name returns "no connector named …", and nothing is posted (tested in Task 2).
5. A request with a foreign `Host` header (DNS rebinding) or a missing or wrong bearer token is rejected, while `localhost:8765` with the right token is accepted (tested in Task 3).

---

### Task 1: `POST /api/v1/search` (retrieval only)

**Files:**
- Create: `src/application/search_service.py`, `src/api/routers/search.py`
- Modify: `src/models.py` (add request/response models), `src/api/dependencies.py` (`get_search_service`), `src/api/routes.py` (mount with `verify_api_key`)
- Test: `tests/test_search_api.py`

**Interfaces:**
- Produces: `SearchRequest(query: str, top_k: int = 5)`, `SearchHit(doc_name: str, page_number: int, version: Optional[int], text: str, score: float)`, `SearchResponse(hits: List[SearchHit])` in `src/models.py`.
- Produces: `SearchService(retriever, reranker, candidate_pool_size: int).search(query: str, top_k: int) -> List[SearchHit]`.
  - Fetch `max(top_k * 4, candidate_pool_size)` candidates with `retriever.search`.
  - If there is a reranker, call `reranker.rerank(query, candidates, top_k=top_k)`; if it raises, fall back to `candidates[:top_k]`.
  - `version` comes from `chunk.metadata.get("doc_version")`.
  - With no retriever, or an empty index, return `[]`.
- Produces: route `POST /api/v1/search` → `SearchResponse`; 503 if `app.state.retriever` is missing.

- [ ] **Step 1: Write the failing tests** in `tests/test_search_api.py`. Use the `client` fixture pattern from `tests/test_lineage_api.py` (TestClient over `src.api.main.app`, uploads via `/api/v1/upload`) and its `_pdf` helper.
  - `test_search_returns_ranked_hits_with_page_and_version`: upload `a.pdf` with text "Bom ly tam ... 10 bar", then POST `{"query": "ap suat toi da", "top_k": 3}`. Expect 200, `hits[0]["doc_name"] == "a.pdf"`, `hits[0]["page_number"] == 1`, `hits[0]["version"] == 1`, and `"10 bar" in hits[0]["text"]`.
  - `test_search_empty_index_returns_no_hits`: no uploads → 200, `{"hits": []}`.
  - `test_search_validates_input`: `query=""` → 422, `top_k=0` → 422, `top_k=21` → 422.
  - `test_search_requires_api_key_when_set`: monkeypatch `settings.api_key = "k"`. No header → 401; `X-API-Key: k` → 200.
  - `test_search_falls_back_when_reranker_fails` (unit test on `SearchService`, no HTTP): a fake retriever returns 3 results and the reranker raises `RuntimeError`, so `search(q, top_k=2)` returns the first 2 candidates' doc/page.

- [ ] **Step 2: Run** `pytest tests/test_search_api.py -q`. Expected: FAIL (404 on `/search`, ImportError for `SearchService`).
- [ ] **Step 3: Implement** the models, `SearchService`, `get_search_service(request)` (reads `app.state.retriever`, `app.state.reranker`, `settings.candidate_pool_size`; 503 when the retriever is None), and the router. Mount it in `src/api/routes.py` with `dependencies=[Depends(verify_api_key)]`. Tag `"Hỏi đáp tài liệu (Q&A)"`, summary `"Tìm đoạn tài liệu liên quan (không gọi LLM)"`.
- [ ] **Step 4: Run** `pytest tests/test_search_api.py -q`. Expected: 5 passed. Then run the full suite. Expected: all pass.
- [ ] **Step 5: Commit** `feat(api): retrieval-only search endpoint`

---

### Task 2: MCP tools over an API client

**Files:**
- Create: `src/mcp_server/__init__.py`, `src/mcp_server/api_client.py`, `src/mcp_server/tools.py`
- Modify: `src/config.py` (add `api_base_url: str = "http://api:8000"`, `mcp_enable_write_tools: bool = False`, `mcp_auth_token: str = ""`, `mcp_port: int = 8765`), `pyproject.toml` (add `mcp>=2.3,<3`)
- Test: `tests/test_mcp_tools.py`

**Interfaces:**
- Consumes: `POST /api/v1/search` (Task 1); existing `POST /api/v1/query`, `GET /api/v1/files`, `GET /api/v1/documents/{name}/versions`, `GET /api/v1/messages/{id}/lineage`, `GET /api/v1/connectors`, `GET /api/v1/sync-jobs/{id}`, `POST /api/v1/connectors/{id}/sync`.
- Produces: `class ApiError(Exception)` holding a user-readable message.
- Produces: `ApiClient(base_url: str, api_key: str = "", transport: httpx.BaseTransport | None = None)`.
  - Methods: `get(path) -> Any` and `post(path, json, timeout: float = 30.0) -> Any`.
  - Mapping to `ApiError` messages:
    - connect/timeout → `"API unreachable at <base_url>"` / `"API timed out after <n>s"`
    - 401 → `"API rejected the API key"`
    - 404 → `"not found: <path>"`
    - 429 → `"rate limited, retry later"`
    - 422 → `"invalid input: <detail>"`
    - other 4xx/5xx → `"API error <status>"`
  - Both methods are synchronous, using httpx.Client; tool functions may be sync.
- Produces: `build_server(client: ApiClient, enable_write_tools: bool) -> MCPServer`, registering these tools with the spec's names and parameters:
  - `search_documents(query: str, top_k: int = 5)`
  - `ask(question: str, session_id: str | None = None)` (timeout 120)
  - `list_documents()`
  - `get_document_versions(doc_name: str)` (URL-encode the name)
  - `get_lineage(message_id: str)`
  - `list_connectors()`
  - `get_sync_job(job_id: str)`
  - `sync_connector(name: str)`, only if `enable_write_tools` is true. It resolves the name through `GET /connectors` and then POSTs.
  - Each tool returns a compact plain-text string; the builder picks the format.
  - `ApiError` is returned as an MCP tool error, with the message text only.

- [ ] **Step 1: Write the failing tests** in `tests/test_mcp_tools.py`.
  - Setup:
    - Build an `ApiClient` over an `httpx.MockTransport` whose handler records each request (method, path, json, headers, timeout from `request.extensions["timeout"]`) and returns canned JSON per path.
    - Wrap the result in `build_server(...)` and call tools through `async with Client(server) as c: await c.call_tool(name, args)`.
    - Mark the tests with `@pytest.mark.anyio`, or use pytest-asyncio as the repo does.
  - Tests:
    - `test_read_tools_listed_and_write_tool_absent_by_default`: the tool names equal the 7 read tools.
    - `test_write_tool_present_when_enabled`: `enable_write_tools=True` → 8 tools including `sync_connector`.
    - `test_search_documents_posts_query_and_formats_hits`:
      - The request is `POST /api/v1/search` with `{"query": "q", "top_k": 3}`.
      - The output contains `a.pdf`, `p.1` and `v1`.
      - A 5,000-char hit text is cut to 1,500 chars with a truncation marker.
    - `test_ask_uses_long_timeout_and_returns_ids`:
      - The recorded read timeout is 120.
      - The output contains the answer, a citation `a.pdf p.2`, and the `message_id` and `session_id`.
      - The output does not contain the text of `retrieved_chunks`.
    - `test_ask_reports_abstention`: `abstained: true` → the output says it abstained.
    - `test_list_connectors_never_shows_config`: the canned connector has `config: {"bucket": "secret-bucket"}`. The output lacks `secret-bucket` but includes the name, type and last job status.
    - `test_get_lineage_shows_chain`: the output includes the doc, version, page and `sync_job_id`/connector when present.
    - `test_sync_connector_resolves_name`: GET connectors, then `POST /api/v1/connectors/7/sync`; the output has the job id.
    - `test_sync_connector_unknown_name`: the output is "no connector named 'x'", and no POST is recorded.
    - `test_api_key_forwarded`: `ApiClient(api_key="k")` → every request has the header `X-API-Key: k`; with `api_key=""` the header is absent.
    - `test_api_errors_become_readable_tool_errors`: parametrized over 401/404/429/500 and `httpx.ConnectError`. The result has `isError` true, the message is in the table above, and the text has no "Traceback".

- [ ] **Step 2: Run** `pytest tests/test_mcp_tools.py -q`. Expected: FAIL with ModuleNotFoundError `src.mcp_server`.
- [ ] **Step 3: Implement** the config fields, `ApiClient`, and `build_server` with the tools.
- [ ] **Step 4: Run** `pytest tests/test_mcp_tools.py -q`. Expected: all pass. Then run the full suite and ruff. Expected: clean.
- [ ] **Step 5: Commit** `feat(mcp): mcp tools over the rag api`

---

### Task 3: HTTP serving, auth, compose service, docs

**Files:**
- Create: `src/mcp_server/app.py`, `src/mcp_server/__main__.py`
- Modify: `docker-compose.yml` (service `mcp`), `.env.example`, `README.md`, `docs/TECHNICAL_DOCUMENTATION.md`
- Test: `tests/test_mcp_app.py`

**Interfaces:**
- Consumes: `build_server`, `ApiClient`, and the settings from Task 2.
- Produces: `create_app(server: MCPServer, auth_token: str) -> Starlette`.
  - `server.streamable_http_app(streamable_http_path="/mcp", transport_security=...)` is wrapped in a pure-ASGI bearer-token check that runs only when `auth_token` is non-empty. It returns 401 JSON `{"error": "unauthorized"}` and compares tokens with `secrets.compare_digest`.
  - DNS-rebinding protection stays on, with allowed hosts `localhost:8765`, `127.0.0.1:8765` (plus `localhost`/`127.0.0.1` without a port).
- Produces: `python -m src.mcp_server` builds the client and server from settings and runs uvicorn on `0.0.0.0:settings.mcp_port`.
- Produces: compose service `mcp`:
  - `build: .`, `command: ["python", "-m", "src.mcp_server"]`.
  - Environment: `API_BASE_URL: http://api:8000`, `API_KEY: ${API_KEY:-}`, `MCP_AUTH_TOKEN: ${MCP_AUTH_TOKEN:-}`, `MCP_ENABLE_WRITE_TOOLS: ${MCP_ENABLE_WRITE_TOOLS:-false}`.
  - `ports: ["127.0.0.1:8765:8765"]`, `depends_on: [api]`, healthcheck disabled (the image probes :8000).

- [ ] **Step 1: Write the failing tests** in `tests/test_mcp_app.py`. They POST an MCP `initialize` JSON-RPC request to `/mcp` with Starlette `TestClient` (headers `Accept: application/json, text/event-stream`, `Content-Type: application/json`, and the right `Host`), using `create_app(build_server(fake_client, False), token)`. The test client must run the app lifespan (`with TestClient(app) as c`).
  - `test_initialize_ok_without_token`: `auth_token=""`, `Host: localhost:8765` → 200.
  - `test_token_required_when_configured`: `auth_token="t"`. No header → 401; `Bearer wrong` → 401; `Bearer t` → 200.
  - `test_foreign_host_rejected`: `Host: evil.example` → 4xx (the SDK's DNS-rebinding guard).
- [ ] **Step 2: Run** `pytest tests/test_mcp_app.py -q`. Expected: FAIL (ImportError for `create_app`).
- [ ] **Step 3: Implement** `create_app` and `__main__`. If the SDK's host matching needs a different form (for example `localhost:*`), use the form that makes `test_foreign_host_rejected` and `test_initialize_ok_without_token` both pass, and record it as a ruling.
- [ ] **Step 4: Run** `pytest tests/test_mcp_app.py -q` and the full suite. Expected: all pass.
- [ ] **Step 5: Compose and docs.**
  - Add the `mcp` service, plus `MCP_AUTH_TOKEN=` and `MCP_ENABLE_WRITE_TOOLS=false` in `.env.example`.
  - README: a feature line, and a section "Dùng với Claude Code" with `docker compose up -d` and `claude mcp add --transport http rag http://localhost:8765/mcp` (plus `--header "Authorization: Bearer $MCP_AUTH_TOKEN"` when a token is set), the tool table, and the write-tool opt-in.
  - TECHNICAL_DOCUMENTATION: an MCP section, and `/search` in the API table.
  - Run `docker compose config -q`. Expected: no output, exit 0.
- [ ] **Step 6: Commit** `feat(mcp): serve over streamable http with compose service and docs`

---

### Manual E2E (after Task 3, before final review)

Use an isolated compose project (as in area 2) so the user's main stack is untouched:
1. Build and start it, then upload one PDF.
2. From the host, connect with the SDK's streamable HTTP client (`Client("http://localhost:<port>/mcp")`). Run `search_documents`, `ask`, and `get_lineage` on the returned `message_id`, and read the outputs.
3. Tear the project down with `down -v`.

Adding the server to Claude Code (`claude mcp add ...`) is the user's step against their own stack. The README documents it.
