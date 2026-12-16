"""Web connector: sitemap discovery, politeness rules, conditional GET."""

import httpx
import pytest

from src.connectors.web import WebConnector

ROBOTS = "User-agent: *\nDisallow: /private/\n"


def _sitemap(*urls):
    body = "".join(f"<url><loc>{u}</loc></url>" for u in urls)
    return f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{body}</urlset>'


def _index(*maps):
    body = "".join(f"<sitemap><loc>{m}</loc></sitemap>" for m in maps)
    return f'<?xml version="1.0"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{body}</sitemapindex>'


class Site:
    def __init__(self, routes):
        self.routes = routes
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        route = self.routes.get(str(request.url))
        if route is None:
            return httpx.Response(404)
        if callable(route):
            return route(request)
        return httpx.Response(200, text=route)


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.slept = 0.0

    def time(self):
        return self.now

    def sleep(self, s):
        self.slept += s
        self.now += s


PUBLIC_IP = "93.184.216.34"


def _conn(site, clock=None, **kw):
    clock = clock or FakeClock()
    client = httpx.Client(transport=httpx.MockTransport(site))
    kw.setdefault("resolve", lambda host: [PUBLIC_IP])
    return WebConnector(client=client, clock=clock.time, sleep=clock.sleep, **kw)


BASE = "https://docs.example.com"


def test_sitemap_and_index_followed_one_level():
    site = Site({
        f"{BASE}/robots.txt": ROBOTS,
        f"{BASE}/sitemap.xml": _index(f"{BASE}/s1.xml"),
        f"{BASE}/s1.xml": _sitemap(f"{BASE}/guide/install", f"{BASE}/guide/"),
    })
    items = list(_conn(site, sitemap_url=f"{BASE}/sitemap.xml").list_items())
    assert [i.uri for i in items] == [f"{BASE}/guide/install", f"{BASE}/guide/"]
    assert [i.key for i in items] == ["guide/install.html", "guide/index.html"]
    assert all(i.fingerprint == "" for i in items)


def test_other_hosts_and_robots_disallow_dropped():
    site = Site({
        f"{BASE}/robots.txt": ROBOTS,
        f"{BASE}/sitemap.xml": _sitemap(f"{BASE}/a", "https://evil.example.org/b", f"{BASE}/private/c"),
    })
    assert [i.uri for i in _conn(site, sitemap_url=f"{BASE}/sitemap.xml").list_items()] == [f"{BASE}/a"]


def test_explicit_urls_and_max_pages_cap():
    site = Site({f"{BASE}/robots.txt": ""})
    urls = [f"{BASE}/p{i}" for i in range(5)]
    assert len(list(_conn(site, urls=urls, max_pages=3).list_items())) == 3


def test_query_string_becomes_safe_key():
    site = Site({f"{BASE}/robots.txt": ""})
    item = next(_conn(site, urls=[f"{BASE}/search?q=bơm&page=2"]).list_items())
    assert item.key.endswith(".html") and "?" not in item.key and "&" not in item.key


def test_conditional_get_304_not_modified(tmp_path):
    def page(request):
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, text="<html><body><p>Hello</p></body></html>", headers={"ETag": '"v1"'})

    site = Site({f"{BASE}/robots.txt": "", f"{BASE}/a": page})
    conn = _conn(site, urls=[f"{BASE}/a"])
    item = next(conn.list_items())
    first = conn.fetch(item, tmp_path / "a.html")
    assert not first.not_modified and (tmp_path / "a.html").read_text().startswith("<html>")
    second = conn.fetch(item, tmp_path / "b.html", previous_fingerprint=first.fingerprint)
    assert second.not_modified and second.fingerprint == first.fingerprint


def test_fingerprint_falls_back_to_last_modified_then_hash(tmp_path):
    site = Site({
        f"{BASE}/robots.txt": "",
        f"{BASE}/lm": lambda r: httpx.Response(200, text="x", headers={"Last-Modified": "Tue, 15 Dec 2026 10:00:00 GMT"}),
        f"{BASE}/plain": lambda r: httpx.Response(200, text="same body"),
    })
    conn = _conn(site, urls=[f"{BASE}/lm", f"{BASE}/plain"])
    lm, plain = list(conn.list_items())
    assert conn.fetch(lm, tmp_path / "1").fingerprint.startswith("lm:")
    fp1 = conn.fetch(plain, tmp_path / "2").fingerprint
    assert fp1.startswith("sha256:") and conn.fetch(plain, tmp_path / "3").fingerprint == fp1


def test_rate_limit():
    clock = FakeClock()
    site = Site({f"{BASE}/robots.txt": "", **{f"{BASE}/p{i}": "<p>x</p>" for i in range(3)}})
    conn = _conn(site, clock, urls=[f"{BASE}/p{i}" for i in range(3)], min_interval_s=1.0)
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as d:
        for i, item in enumerate(conn.list_items()):
            conn.fetch(item, Path(d) / f"{i}.html")
    page_requests = [r for r in site.requests if "/p" in r.url.path]
    assert len(page_requests) == 3 and clock.slept >= 2.0


def test_http_error_raises(tmp_path):
    site = Site({f"{BASE}/robots.txt": "", f"{BASE}/gone": lambda r: httpx.Response(500)})
    conn = _conn(site, urls=[f"{BASE}/gone"])
    with pytest.raises(httpx.HTTPStatusError):
        conn.fetch(next(conn.list_items()), tmp_path / "x.html")


def test_sitemap_unreachable_raises():
    site = Site({f"{BASE}/robots.txt": ""})
    with pytest.raises(httpx.HTTPStatusError):
        list(_conn(site, sitemap_url=f"{BASE}/sitemap.xml").list_items())


@pytest.mark.parametrize("ip", ["169.254.169.254", "10.0.0.5", "127.0.0.1", "::1", "172.18.0.3"])
def test_private_addresses_refused(ip):
    site = Site({f"{BASE}/robots.txt": "", f"{BASE}/a": "<html><body>secret</body></html>"})
    conn = _conn(site, urls=[f"{BASE}/a"], resolve=lambda host: [ip])
    with pytest.raises(ValueError, match="private"):
        list(conn.list_items())
    assert site.requests == []


def test_private_addresses_allowed_when_opted_in():
    site = Site({f"{BASE}/robots.txt": "", f"{BASE}/a": "<html><body>ok</body></html>"})
    conn = _conn(site, urls=[f"{BASE}/a"], resolve=lambda host: ["10.0.0.5"], allow_private=True)
    assert [i.uri for i in conn.list_items()] == [f"{BASE}/a"]


def test_only_http_schemes_accepted():
    with pytest.raises(ValueError, match="http"):
        _conn(Site({}), urls=["file:///etc/passwd"])


def test_redirect_to_another_host_refused(tmp_path):
    site = Site({
        f"{BASE}/robots.txt": "",
        f"{BASE}/a": lambda r: httpx.Response(302, headers={"location": "http://qdrant:6333/collections"}),
        "http://qdrant:6333/collections": "internal",
    })
    conn = _conn(site, urls=[f"{BASE}/a"])
    item = next(iter(conn.list_items()))
    with pytest.raises(ValueError, match="redirect"):
        conn.fetch(item, tmp_path / "a.html")
    assert all(r.url.host != "qdrant" for r in site.requests)


def test_same_host_redirect_followed(tmp_path):
    site = Site({
        f"{BASE}/robots.txt": "",
        f"{BASE}/a": lambda r: httpx.Response(301, headers={"location": "/b"}),
        f"{BASE}/b": "<html><body>moved here</body></html>",
    })
    conn = _conn(site, urls=[f"{BASE}/a"])
    item = next(iter(conn.list_items()))
    conn.fetch(item, tmp_path / "a.html")
    assert "moved here" in (tmp_path / "a.html").read_text()
