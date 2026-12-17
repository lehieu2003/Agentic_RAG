"""Streamable-HTTP app: optional bearer token and DNS-rebinding protection."""

import httpx
import mcp.types as mcp_types
from starlette.testclient import TestClient

from src.mcp_server.api_client import ApiClient
from src.mcp_server.app import create_app
from src.mcp_server.tools import build_server

INIT = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {
        "protocolVersion": mcp_types.LATEST_PROTOCOL_VERSION,
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
BASE_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _app(token=""):
    client = ApiClient("http://api:8000", transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[])))
    return create_app(build_server(client, enable_write_tools=False), auth_token=token)


def _init(c, host="localhost:8765", **headers):
    return c.post("/mcp", json=INIT, headers={**BASE_HEADERS, "Host": host, **headers})


def test_initialize_ok_without_token():
    with TestClient(_app(), base_url="http://localhost:8765") as c:
        r = _init(c)
        assert r.status_code == 200, r.text


def test_token_required_when_configured():
    with TestClient(_app("t"), base_url="http://localhost:8765") as c:
        assert _init(c).status_code == 401
        assert _init(c, Authorization="Bearer wrong").status_code == 401
        assert _init(c, Authorization="Bearer t").status_code == 200


def test_loopback_ip_host_accepted():
    with TestClient(_app(), base_url="http://127.0.0.1:8765") as c:
        assert _init(c, host="127.0.0.1:8765").status_code == 200


def test_foreign_host_rejected():
    with TestClient(_app(), base_url="http://localhost:8765") as c:
        r = _init(c, host="evil.example")
        assert 400 <= r.status_code < 500
