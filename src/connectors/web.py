"""Web connector: pages from a sitemap (index followed one level) or a URL list.

Politeness: same host only, robots.txt respected, at most one request per
``min_interval_s``, at most ``max_pages`` pages. Change detection uses a
conditional GET built from the previous fingerprint (``etag:`` / ``lm:``);
servers sending neither header fall back to a content hash.
"""

from __future__ import annotations

import hashlib
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Callable, Iterator, List, Optional
from urllib.parse import unquote, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from src.connectors.base import FetchResult, ItemRef

_SM_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
_UNSAFE = re.compile(r"[^\w.\-]+", re.UNICODE)


class WebConnector:
    kind = "web"
    CONFIG_KEYS = {"sitemap_url", "urls", "max_pages", "min_interval_s", "user_agent"}

    def __init__(
        self,
        sitemap_url: Optional[str] = None,
        urls: Optional[List[str]] = None,
        max_pages: int = 200,
        min_interval_s: float = 1.0,
        client: Optional[httpx.Client] = None,
        user_agent: str = "agentic-rag-ingest/1.0",
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not sitemap_url and not urls:
            raise ValueError("A web connector needs 'sitemap_url' or 'urls'.")
        self.sitemap_url = sitemap_url
        self.urls = list(urls or [])
        self.max_pages = int(max_pages)
        self.min_interval_s = float(min_interval_s)
        self.user_agent = user_agent
        self._client = client or httpx.Client(timeout=30.0, follow_redirects=True)
        self._clock, self._sleep = clock, sleep
        self._last_request: Optional[float] = None
        self.host = urlsplit(sitemap_url or self.urls[0]).netloc
        self._robots: Optional[RobotFileParser] = None

    # ------------------------------------------------------------------ #
    def _get(self, url: str, headers: Optional[dict] = None) -> httpx.Response:
        if self._last_request is not None:
            wait = self.min_interval_s - (self._clock() - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._clock()
        return self._client.get(url, headers={"User-Agent": self.user_agent, **(headers or {})})

    def _allowed(self, url: str) -> bool:
        if urlsplit(url).netloc != self.host:
            return False
        if self._robots is None:
            scheme = urlsplit(self.sitemap_url or self.urls[0]).scheme
            self._robots = RobotFileParser()
            r = self._get(f"{scheme}://{self.host}/robots.txt")
            self._robots.parse(r.text.splitlines() if r.status_code == 200 else [])
        return self._robots.can_fetch(self.user_agent, url)

    def _sitemap_urls(self, url: str, depth: int = 0) -> List[str]:
        r = self._get(url)
        r.raise_for_status()
        root = ET.fromstring(r.content)
        locs = [el.text.strip() for el in root.iter(f"{_SM_NS}loc") if el.text]
        if root.tag == f"{_SM_NS}sitemapindex":
            if depth >= 1:
                return []
            return [u for sm in locs for u in self._sitemap_urls(sm, depth + 1)]
        return locs

    @staticmethod
    def key_for(url: str) -> str:
        parts = urlsplit(url)
        path = unquote(parts.path).strip("/")
        if not path or parts.path.endswith("/"):
            path = f"{path}/index" if path else "index"
        if parts.query:
            path += "_" + unquote(parts.query)
        segments = [_UNSAFE.sub("_", unicodedata.normalize("NFC", s)) or "_" for s in path.split("/")]
        key = "/".join(segments)
        key = re.sub(r"\.html?$", "", key)
        return key + ".html"

    def list_items(self) -> Iterator[ItemRef]:
        candidates = self._sitemap_urls(self.sitemap_url) if self.sitemap_url else self.urls
        seen, count = set(), 0
        for url in candidates:
            if count >= self.max_pages:
                break
            if url in seen or not self._allowed(url):
                continue
            seen.add(url)
            count += 1
            key = self.key_for(url)
            yield ItemRef(key=key, fingerprint="", display_name=key.rsplit("/", 1)[-1], uri=url)

    def fetch(self, item: ItemRef, dest: Path, previous_fingerprint: Optional[str] = None) -> FetchResult:
        headers = {}
        if previous_fingerprint and previous_fingerprint.startswith("etag:"):
            headers["If-None-Match"] = previous_fingerprint[5:]
        elif previous_fingerprint and previous_fingerprint.startswith("lm:"):
            headers["If-Modified-Since"] = previous_fingerprint[3:]
        r = self._get(item.uri, headers)
        if r.status_code == 304 and previous_fingerprint:
            return FetchResult(fingerprint=previous_fingerprint, not_modified=True)
        r.raise_for_status()
        dest.write_bytes(r.content)
        if r.headers.get("etag"):
            fingerprint = f"etag:{r.headers['etag']}"
        elif r.headers.get("last-modified"):
            fingerprint = f"lm:{r.headers['last-modified']}"
        else:
            fingerprint = f"sha256:{hashlib.sha256(r.content).hexdigest()}"
        return FetchResult(fingerprint=fingerprint)
