# MCP Server: Design

Date: 2026-12-17 · Status: awaiting approval

## Intent

Make the RAG system usable from an AI client (Claude Code first) through the Model Context Protocol, so
the agent can search the user's documents, get cited answers, and inspect lineage and sync status
without leaving the editor. This is the fourth area of the "AI Data Engineer" upgrade: data made ready
for agents, on top of the lineage (area 1) and multi-source ingestion (area 2) already built.

Success: with the docker stack running, one `claude mcp add` command connects Claude Code. Asking
"find the part of my documents about X" calls `search_documents` and returns passages with document
and page. Asking "where did that answer come from?" calls `get_lineage`.

## Goals / non-goals / anti-goals

- Goals: read tools over existing data; one opt-in write tool (sync); runs as a compose service;
  works with Claude Code over streamable HTTP.
- Non-goals: public/remote exposure, OAuth, MCP resources and prompts, upload or delete tools,
  stdio transport, Claude Desktop-specific setup.
- Anti-goals: the MCP container loading ML models, secrets appearing in tool output, and write
  actions reachable without an explicit opt-in.

## Approaches (picked: A)

- **A. Separate `mcp` container that calls the API over HTTP (chosen).** Models stay loaded only in the
  API, the API's `API_KEY` gate is reused, failures are isolated from the UI, and it is testable
  with a mocked HTTP transport. Cost: one more container and one internal network hop, which is
  negligible next to reranking.
- B. MCP mounted inside the FastAPI process. Rejected because it entangles the MCP session lifespan
  with the API's lifespan (reconcile, listener), and the MCP server and UI would fail together.
- C. stdio launched by the client. Rejected because it needs Python and the venv on the host,
  against "everything runs in docker".

## Design

### API addition: `POST /search`

Retrieval only, with no LLM call. Body: `{query: str (1..2000 chars), top_k: int = 5 (1..20)}`. It runs
the same hybrid + rerank path `/query` uses (active versions only) and returns
`{hits: [{doc_name, page_number, version, text, score}]}`. Behind `verify_api_key` and the existing
rate limiter. Empty index → `hits: []`.

### MCP service

- Package `src/mcp_server/`, Python `mcp` SDK (pin `mcp>=2.3,<3`), streamable HTTP on
  `0.0.0.0:8765`, path `/mcp`. Compose service `mcp` uses the same image, runs
  `python -m src.mcp_server`, depends on `api`, and publishes **`127.0.0.1:8765` only**.
- Talks to `API_BASE_URL` (default `http://api:8000`) with httpx; forwards `API_KEY` as `X-API-Key`
  when set. Timeouts: 120 s for `ask`, 30 s for everything else.

### Tools

| Tool | Default | Calls | Returns (compact, text-first) |
|---|---|---|---|
| `search_documents(query, top_k=5)` | on | `POST /search` | ranked passages: `doc_name p.N (vX)` plus text cut at 1,500 chars |
| `ask(question, session_id=None)` | on | `POST /query` | answer, citations, `abstained`, `message_id`, `session_id` (no raw chunks) |
| `list_documents()` | on | `GET /files` | names, connector, active version |
| `get_document_versions(doc_name)` | on | `GET /documents/{name}/versions` | versions with status and dates |
| `get_lineage(message_id)` | on | `GET /messages/{id}/lineage` | chunks → version → ingestion run → sync job / connector |
| `list_connectors()` | on | `GET /connectors` | name, type, schedule, enabled, last job status and counts (config never returned) |
| `get_sync_job(job_id)` | on | `GET /sync-jobs/{id}` | status, counts, error |
| `sync_connector(name)` | **off** | resolve name → `POST /connectors/{id}/sync` | the queued job id |

`sync_connector` is registered only when `MCP_ENABLE_WRITE_TOOLS=true`.

### Auth and safety

- The port is bound to localhost only. An optional `MCP_AUTH_TOKEN`: when set, requests must carry
  `Authorization: Bearer <token>` (passed via `claude mcp add --header`). When unset, the server
  is open on localhost only.
- API errors become readable tool errors, for example "API unreachable at …", "document not found"
  or "rate limited". Stack traces and secrets never appear in tool output.

### Usage (documented in README)

```
docker compose up -d
claude mcp add --transport http rag http://localhost:8765/mcp
```

## Testing

- `/search` gets API tests: it returns hits from the in-memory retriever, validates its input,
  requires the API key when one is set, and returns `[]` for an empty index.
- The MCP tools are tested through an in-memory MCP client session against an httpx `MockTransport`.
  The tests check that each tool maps to the right request and that the write tool is absent by
  default and present when enabled. They also cover the bearer-token check and the error mapping.
- Manual E2E: compose up, `claude mcp add`, run a search, an ask and a lineage lookup.

## Left to the builder

The exact output formatting of each tool, internal module layout, and `mcp` SDK API details
(FastMCP vs. low-level server) as the 2.x SDK dictates.
