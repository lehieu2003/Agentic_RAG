"""Web connector: pages from a sitemap (index followed one level) or a URL list.

Politeness: same host only, robots.txt respected, at most one request per
``min_interval_s``, at most ``max_pages`` pages.

Safety: http(s) only; every request, redirect hops included, must resolve to a public
address (no private, loopback or link-local hosts unless ``WEB_ALLOW_PRIVATE_HOSTS``),
and redirects are followed by hand, at most ``_MAX_REDIRECTS``, on the same host only. Change detection uses a
conditional GET built from the previous fingerprint (``etag:`` / ``lm:``);
servers sending neither header fall back to a content hash.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
import socket
import time
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Callable, Iterator, List, Optional
from urllib.parse import unquote, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from src.config import settings
from src.connectors.base import FetchResult, ItemRef

_SM_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
_UNSAFE = re.compile(r"[^\w.\-]+", re.UNICODE)
_MAX_REDIRECTS = 5


def _resolve_ips(host: str) -> List[str]:
    return [info[4][0] for info in socket.getaddrinfo(host, None)]


def _check_scheme(url: str) -> None:
    if urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).hostname:
        raise ValueError(f"Only http(s) URLs can be crawled: {url!r}")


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
        resolve: Callable[[str], List[str]] = _resolve_ips,
        allow_private: Optional[bool] = None,
    ) -> None:
        if not sitemap_url and not urls:
            raise ValueError("A web connector needs 'sitemap_url' or 'urls'.")
        for url in ([sitemap_url] if sitemap_url else []) + list(urls or []):
            _check_scheme(url)
        self._resolve = resolve
        self._allow_private = settings.web_allow_private_hosts if allow_private is None else allow_private
        self.sitemap_url = sitemap_url
        self.urls = list(urls or [])
        self.max_pages = int(max_pages)
        self.min_interval_s = float(min_interval_s)
        self.user_agent = user_agent
        self._client = client or httpx.Client(timeout=30.0, follow_redirects=False)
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
        origin = urlsplit(url).netloc
        for _ in range(_MAX_REDIRECTS + 1):
            self._check_public(url)
            r = self._client.get(url, headers={"User-Agent": self.user_agent, **(headers or {})})
            if not r.has_redirect_location:
                return r
            target = urljoin(url, r.headers["location"])
            if urlsplit(target).netloc != origin:
                raise ValueError(f"Refusing redirect from {url} to another host: {target}")
            _check_scheme(target)
            url = target
        raise ValueError(f"Too many redirects from {origin}")

    def _check_public(self, url: str) -> None:
        _check_scheme(url)
        if self._allow_private:
            return
        host = urlsplit(url).hostname
        try:
            ips = self._resolve(host)
        except OSError as e:
            raise ValueError(f"Cannot resolve {host}: {e}") from e
        for ip in ips:
            addr = ipaddress.ip_address(ip.split("%", 1)[0])
            if not addr.is_global:
                raise ValueError(
                    f"Refusing to fetch {host}: it resolves to private address {ip} "
                    "(set WEB_ALLOW_PRIVATE_HOSTS=true for a trusted intranet site)"
                )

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
