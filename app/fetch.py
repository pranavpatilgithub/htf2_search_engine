"""Fetch a page with httpx, with limits."""
from urllib.parse import urlsplit

import httpx

from .errors import ApiError

MAX_BYTES = 5 * 1024 * 1024
TIMEOUT = httpx.Timeout(15.0, connect=10.0)
HEADERS = {
    "User-Agent": "agent-search/0.1 (+local)",
    "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
}


def check_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ApiError(400, "invalid_url", "url must be an absolute http(s) URL.")


async def fetch(url: str) -> tuple[bytes, str | None, httpx.Headers, str]:
    """Return (body, charset, headers, final_url)."""
    check_url(url)
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=TIMEOUT, headers=HEADERS,
                                     max_redirects=5) as client:
            async with client.stream("GET", url) as r:
                if r.status_code >= 400:
                    raise ApiError(502, "upstream_http_error", f"The page returned HTTP {r.status_code}.")
                ctype = r.headers.get("content-type", "").lower()
                if ctype and "html" not in ctype:
                    raise ApiError(415, "unsupported_content_type",
                                   f"Only HTML pages are supported (got {ctype.split(';')[0]}).")
                chunks, size = [], 0
                async for chunk in r.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise ApiError(413, "page_too_large", f"Page is larger than {MAX_BYTES // (1024*1024)} MB.")
                    chunks.append(chunk)
                body = b"".join(chunks)
                if not ctype and b"<html" not in body[:4096].lower():
                    raise ApiError(415, "unsupported_content_type", "Only HTML pages are supported.")
                return body, r.charset_encoding, r.headers, str(r.url)
    except ApiError:
        raise
    except httpx.TimeoutException:
        raise ApiError(504, "fetch_timeout", "Timed out fetching the page.")
    except httpx.TooManyRedirects:
        raise ApiError(502, "fetch_failed", "Too many redirects.")
    except httpx.HTTPError as e:
        raise ApiError(502, "fetch_failed", f"Could not fetch the page ({type(e).__name__}).")
