"""Thin synchronous HTTP client for the RAG API, with errors mapped to readable messages."""

from typing import Any, Optional

import httpx

API_PREFIX = "/api/v1"
DEFAULT_TIMEOUT = 30.0


class ApiError(Exception):
    """A failed API call, carrying a message safe to show to the MCP client."""


def _detail(response: httpx.Response) -> str:
    try:
        detail = response.json().get("detail")
    except Exception:
        return ""
    if isinstance(detail, list):
        return "; ".join(str(d.get("msg", d)) if isinstance(d, dict) else str(d) for d in detail)
    return str(detail or "")


class ApiClient:
    """Calls ``{base_url}/api/v1{path}``; forwards ``X-API-Key`` when one is configured."""

    def __init__(self, base_url: str, api_key: str = "", transport: Optional[httpx.BaseTransport] = None) -> None:
        self.base_url = base_url.rstrip("/")
        headers = {"X-API-Key": api_key} if api_key else {}
        self._http = httpx.Client(base_url=self.base_url, headers=headers, transport=transport)

    def get(self, path: str, timeout: float = DEFAULT_TIMEOUT) -> Any:
        return self._request("GET", path, None, timeout)

    def post(self, path: str, json: Any = None, timeout: float = DEFAULT_TIMEOUT) -> Any:
        return self._request("POST", path, json, timeout)

    def _request(self, method: str, path: str, json: Any, timeout: float) -> Any:
        try:
            response = self._http.request(method, API_PREFIX + path, json=json, timeout=timeout)
        except httpx.TimeoutException:
            raise ApiError(f"API timed out after {timeout:g}s") from None
        except httpx.TransportError:
            raise ApiError(f"API unreachable at {self.base_url}") from None
        status = response.status_code
        if status < 400:
            return response.json() if response.content else None
        if status == 401:
            raise ApiError("API rejected the API key (set API_KEY for the MCP server)")
        if status == 404:
            raise ApiError(f"not found: {path}")
        if status == 422:
            raise ApiError(f"invalid input: {_detail(response)}")
        if status == 429:
            raise ApiError("rate limited, retry later")
        if status == 503:
            raise ApiError("API not ready yet (503), retry shortly: models may still be loading")
        detail = _detail(response) if status < 500 else ""
        raise ApiError(f"API error {status}" + (f": {detail}" if detail else ""))
