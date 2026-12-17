"""Run the MCP server: ``python -m src.mcp_server`` (streamable HTTP on MCP_PORT, path /mcp)."""

import logging

import uvicorn

from src.config import settings
from src.mcp_server.api_client import ApiClient
from src.mcp_server.app import create_app
from src.mcp_server.tools import build_server


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    client = ApiClient(settings.api_base_url, api_key=settings.api_key)
    server = build_server(client, enable_write_tools=settings.mcp_enable_write_tools)
    app = create_app(server, auth_token=settings.mcp_auth_token)
    logging.getLogger(__name__).info(
        "MCP server on :%d/mcp -> %s (write tools %s, token %s)",
        settings.mcp_port, settings.api_base_url,
        "on" if settings.mcp_enable_write_tools else "off",
        "required" if settings.mcp_auth_token else "not set",
    )
    uvicorn.run(app, host="0.0.0.0", port=settings.mcp_port)


if __name__ == "__main__":
    main()
