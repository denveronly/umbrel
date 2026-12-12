"""One polite HTTP client for every data source: per-host pacing, retries, real errors."""
from __future__ import annotations

import asyncio
import ssl
import time
from urllib.parse import urlsplit

import httpx

from . import __version__

GENERIC_UA = f"InsiderDesk/{__version__} (self-hosted filing monitor)"

# Minimum seconds between requests to one host. SEC allows 10 req/s; stay well under.
PACE = {
    "www.sec.gov": 0.3,
    "efdsearch.senate.gov": 1.5,
    "disclosures-clerk.house.gov": 1.0,
    "data-api.polymarket.com": 0.15,
    "api.telegram.org": 1.0,           # Telegram allows about one message a second per chat
    "query1.finance.yahoo.com": 0.6,   # daily closes for the Results desk
    "api.hyperliquid.xyz": 0.25,       # weight-based limit of 1200 a minute per IP
    "stats-data.hyperliquid.xyz": 2.0,
    "mempool.space": 0.5,
    "api.nearblocks.io": 10.5,         # free plan: 6 calls a minute
}


class HttpError(Exception):
    def __init__(self, status: int, url: str, body: str = ""):
        self.status, self.url, self.body = status, url, body[:300]
        host = urlsplit(url).netloc
        if status:
            super().__init__(f"HTTP {status} from {host}")
        else:  # never got an answer: DNS, TLS, timeout, connection refused
            super().__init__(f"could not reach {host} ({self.body[:120] or 'network error'})")


class Blocked(HttpError):
    """The site refused us (403/401/bot wall). Back off instead of hammering."""


_client: httpx.AsyncClient | None = None
_last: dict[str, float] = {}
_locks: dict[str, asyncio.Lock] = {}


def new_client(**kw) -> httpx.AsyncClient:
    """A client with our defaults. Uses the system trust store (not a bundled one), so a
    proxy's CA or SSL_CERT_FILE is honoured."""
    kw.setdefault("timeout", httpx.Timeout(30, connect=15))
    kw.setdefault("follow_redirects", True)
    kw.setdefault("verify", ssl.create_default_context())
    kw.setdefault("headers", {"User-Agent": GENERIC_UA})
    return httpx.AsyncClient(**kw)


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = new_client()
    return _client


async def close() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


async def _pace(host: str) -> None:
    gap = PACE.get(host, 0.2)
    lock = _locks.setdefault(host, asyncio.Lock())
    async with lock:
        wait = _last.get(host, 0) + gap - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        _last[host] = time.monotonic()


async def request(method: str, url: str, *, retries: int = 2, ok: tuple[int, ...] = (200,),
                  cli: httpx.AsyncClient | None = None, **kw) -> httpx.Response:
    host = urlsplit(url).netloc
    c = cli or client()
    last: Exception | None = None
    for attempt in range(retries + 1):
        await _pace(host)
        try:
            r = await c.request(method, url, **kw)
        except httpx.HTTPError as e:
            last = e
        else:
            if r.status_code in ok:
                return r
            if r.status_code in (401, 403):
                raise Blocked(r.status_code, url, r.text)
            if r.status_code == 429 or r.status_code >= 500:
                last = HttpError(r.status_code, url, r.text)
                retry_after = r.headers.get("retry-after", "")
                if retry_after.replace(".", "", 1).isdigit():
                    await asyncio.sleep(min(float(retry_after), 30))
            else:
                raise HttpError(r.status_code, url, r.text)
        if attempt < retries:
            await asyncio.sleep(1.5 * (attempt + 1))
    if isinstance(last, HttpError):
        raise last
    raise HttpError(0, url, f"{type(last).__name__}: {last}")


async def get(url: str, **kw) -> httpx.Response:
    return await request("GET", url, **kw)
