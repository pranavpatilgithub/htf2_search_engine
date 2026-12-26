import asyncio
import ipaddress
import os
import re
from typing import Optional
from urllib.parse import urljoin, urlparse

import httpx

from bs4 import BeautifulSoup, Tag

from cache import AsyncPageCache, ParsedPage, ParsedSlice, account_scope_hash
from chunker import estimate_tokens, slice_plain_text, slice_soup
from config import FETCH_TIMEOUT_SEC, MAX_PAGE_BYTES, SEC_USER_AGENT, USER_AGENT
from models import AccountInput, EngineError, WarningItem
from pdf_parser import parse_pdf_bytes
from sanitizer import (
    INJECTION_PATTERNS,
    find_stylesheet_links,
    sanitize_html,
    strip_zero_width,
)

UNSUPPORTED_MIME_PREFIXES = (
    "image/",
    "audio/",
    "video/",
    "font/",
    "application/zip",
    "application/gzip",
    "application/x-tar",
    "application/octet-stream",
)

BLOCKED_METADATA_HOSTS = {
    "metadata.google.internal",
    "metadata",
    "169.254.169.254",
    "100.100.100.200",
    "0.0.0.0",
}


def _origin_tuple(url: str) -> tuple[str, str, int]:
    """Extract normalized (scheme, hostname, effective_port) for strict same-origin comparisons."""
    p = urlparse(url)
    scheme = (p.scheme or "").lower()
    host = (p.hostname or "").lower()
    port = p.port or (443 if scheme == "https" else 80)
    return (scheme, host, port)


def same_origin(url_a: str, url_b: str) -> bool:
    """Return True if two URLs share the exact same scheme, hostname, and port."""
    if not url_a or not url_b:
        return False
    return _origin_tuple(url_a) == _origin_tuple(url_b)


def _is_private_or_loopback_host(host: str) -> bool:
    """Return True if `host` is localhost or a private, loopback, link-local, or reserved IP."""
    h = host.strip("[]").lower()
    if h in ("localhost", "localhost.localdomain"):
        return True
    try:
        ip = ipaddress.ip_address(h)
        return (
            ip.is_loopback
            or ip.is_private
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_unspecified
            or ip.is_reserved
        )
    except ValueError:
        return False


def validate_http_url(url: str, allow_private: bool = True) -> str:
    """
    Validate HTTP(S) URL and block SSRF against cloud metadata endpoints,
    our own engine listener port, and unauthorized cross-origin redirects to private IPs.
    """
    u = (url or "").strip()
    parsed = urlparse(u)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise EngineError(
            "unsupported", "URL must be a valid HTTP or HTTPS address.", status_code=400
        )

    host = parsed.hostname.lower()
    if host in BLOCKED_METADATA_HOSTS:
        raise EngineError("blocked", "Target host is blocked by security policy.", status_code=403)

    # Always block link-local / cloud metadata / unspecified IPs
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
        if ip.is_link_local or ip.is_unspecified or ip.is_multicast:
            raise EngineError(
                "blocked", "Target IP range is blocked by security policy.", status_code=403
            )
    except ValueError:
        pass

    # Prevent SSRF self-recursion against our own FastAPI port
    engine_port = int(os.getenv("PORT", "8787"))
    eff_port = parsed.port or (443 if scheme == "https" else 80)
    if host in ("127.0.0.1", "localhost", "::1") and eff_port == engine_port:
        raise EngineError("blocked", "Cannot fetch the engine's own listener port.", status_code=403)

    if not allow_private and _is_private_or_loopback_host(host):
        raise EngineError(
            "blocked", "Cross-origin redirect to private/loopback network blocked.", status_code=403
        )

    return u


class AuthSessionStore:
    """In-memory cookie cache for benchmark test-site accounts. Never logs credentials."""

    def __init__(self) -> None:
        """Initialize in-memory origin-scoped cookie storage for authenticated benchmark sessions."""
        self._cookies_by_scope: dict[str, tuple[tuple[str, str, int], str]] = {}

    def allowed_origin_url(self, target_url: str, account: AccountInput) -> str:
        """Return the anchor origin URL where `account` credentials are permitted to be sent."""
        if account.login_url and account.login_url.strip():
            return account.login_url.strip()
        return target_url

    def get_cookie_header_for_url(
        self, target_url: str, account: Optional[AccountInput]
    ) -> Optional[str]:
        """Return the Cookie header for `target_url` only if it matches the account's allowed origin."""
        if account is None:
            return None
        anchor = self.allowed_origin_url(target_url, account)
        if not same_origin(target_url, anchor):
            return None

        parts: list[str] = []
        scope = account_scope_hash(account)
        cached = self._cookies_by_scope.get(scope)
        # Prefer freshly logged-in session cookies first, then supplied account.cookie
        if cached and cached[0] == _origin_tuple(target_url) and cached[1]:
            parts.append(cached[1])
        elif account.cookie and account.cookie.strip():
            raw_c = account.cookie.strip()
            first_pair = (
                raw_c.split(";")[0].strip()
                if ("path=" in raw_c.lower() or "httponly" in raw_c.lower())
                else raw_c
            )
            parts.append(first_pair)

        return "; ".join(p for p in parts if p) if parts else None

    async def perform_login_if_needed(
        self,
        client: httpx.AsyncClient,
        target_url: str,
        account: Optional[AccountInput],
        force: bool = False,
    ) -> None:
        """Authenticate against `account.login_url` (with CSRF form inspection) and cache session cookies."""
        if account is None or not account.login_url.strip():
            return
        if not (account.username or account.password):
            return
        if not same_origin(target_url, account.login_url):
            return

        scope = account_scope_hash(account)
        if not force and (account.cookie.strip() or scope in self._cookies_by_scope):
            return

        login_url = validate_http_url(account.login_url)
        jar = httpx.Cookies()
        headers = {"User-Agent": USER_AGENT}

        try:
            # Step A: GET login_url first to grab CSRF hidden inputs & initial session cookie
            form_action = login_url
            form_data: dict[str, str] = {}
            user_field = "username"
            pass_field = "password"
            try:
                get_resp = await client.get(
                    login_url,
                    headers=headers,
                    follow_redirects=False,
                    timeout=min(6.0, FETCH_TIMEOUT_SEC),
                )
                jar.extract_cookies(get_resp)
                if "html" in (get_resp.headers.get("content-type") or "").lower():
                    lsoup = BeautifulSoup(get_resp.text, "lxml")
                    lform = lsoup.find("form")
                    if isinstance(lform, Tag):
                        act = str(lform.get("action") or "").strip()
                        if act:
                            form_action = urljoin(login_url, act)
                        for inp in lform.find_all("input"):
                            if not isinstance(inp, Tag):
                                continue
                            iname = str(inp.get("name") or "").strip()
                            itype = str(inp.get("type") or "text").lower()
                            ival = str(inp.get("value") or "")
                            if not iname:
                                continue
                            if itype == "hidden":
                                form_data[iname] = ival
                            elif itype == "password":
                                pass_field = iname
                            elif itype in ("text", "email") and user_field == "username":
                                user_field = iname
            except Exception:
                pass

            form_data[user_field] = account.username
            form_data[pass_field] = account.password

            post_headers = dict(headers)
            init_cookies = "; ".join(f"{k}={v}" for k, v in jar.items())
            if init_cookies:
                post_headers["Cookie"] = init_cookies

            if not same_origin(form_action, login_url):
                form_action = login_url

            resp = await client.post(
                form_action,
                data=form_data,
                headers=post_headers,
                follow_redirects=False,
                timeout=FETCH_TIMEOUT_SEC,
            )
            jar.extract_cookies(resp)
            if resp.status_code in (400, 415, 422) and not [k for k in jar.keys()]:
                resp_json = await client.post(
                    form_action,
                    json={"username": account.username, "password": account.password},
                    headers=post_headers,
                    follow_redirects=False,
                    timeout=FETCH_TIMEOUT_SEC,
                )
                jar.extract_cookies(resp_json)

            cookie_pairs = [f"{k}={v}" for k, v in jar.items()]
            if cookie_pairs:
                # Freshly obtained login cookies supersede any stale request cookie
                self._cookies_by_scope[scope] = (
                    _origin_tuple(login_url),
                    "; ".join(cookie_pairs),
                )
        except Exception:
            return


auth_sessions = AuthSessionStore()


async def fetch_raw_url(
    client: httpx.AsyncClient,
    url: str,
    account: Optional[AccountInput] = None,
    max_bytes: int = MAX_PAGE_BYTES,
    timeout_sec: float = FETCH_TIMEOUT_SEC,
) -> tuple[str, int, str, bytes, bool]:
    """
    Fetch URL with manual redirect following, SSRF checks, and transient 1-retry resilience.
    Account cookies NEVER leak cross-origin.
    """
    initial_url = validate_http_url(url, allow_private=True)
    initial_was_private = _is_private_or_loopback_host(urlparse(initial_url).hostname or "")
    current_url = initial_url
    await auth_sessions.perform_login_if_needed(client, current_url, account, force=False)

    tried_relogin = False
    retried_transient = False

    for _hop in range(7):
        host_l = (urlparse(current_url).hostname or "").lower()
        ua = SEC_USER_AGENT if host_l.endswith("sec.gov") else USER_AGENT
        headers = {
            "User-Agent": ua,
            "Accept": "text/html,application/xhtml+xml,application/pdf,application/json,text/plain;q=0.9,*/*;q=0.5",
        }
        cookie_hdr = auth_sessions.get_cookie_header_for_url(current_url, account)
        if cookie_hdr:
            headers["Cookie"] = cookie_hdr

        try:
            async with client.stream(
                "GET",
                current_url,
                headers=headers,
                follow_redirects=False,
                timeout=timeout_sec,
            ) as resp:
                status = resp.status_code

                if status in (429, 502, 503, 504) and not retried_transient:
                    retried_transient = True
                    await asyncio.sleep(0.3)
                    continue

                if (
                    status in (401, 403)
                    and not tried_relogin
                    and account is not None
                    and account.login_url
                    and (account.username or account.password)
                    and same_origin(current_url, account.login_url)
                ):
                    tried_relogin = True
                    await auth_sessions.perform_login_if_needed(
                        client, current_url, account, force=True
                    )
                    continue

                if status in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("location")
                    if not loc:
                        raise EngineError(
                            "not_found", "Redirect missing Location header.", status_code=502
                        )
                    next_raw = urljoin(current_url, loc)
                    # Allow private target on redirect ONLY if initial request was already targeting that same origin
                    allow_priv = initial_was_private and same_origin(initial_url, next_raw)
                    current_url = validate_http_url(next_raw, allow_private=allow_priv)
                    continue

                ctype = (resp.headers.get("content-type") or "text/html").lower()
                chunks: list[bytes] = []
                total = 0
                truncated = False
                async for chunk in resp.aiter_bytes():
                    if total + len(chunk) > max_bytes:
                        keep = max_bytes - total
                        if keep > 0:
                            chunks.append(chunk[:keep])
                        truncated = True
                        break
                    chunks.append(chunk)
                    total += len(chunk)

                return current_url, status, ctype, b"".join(chunks), truncated
        except EngineError:
            raise
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            if not retried_transient:
                retried_transient = True
                await asyncio.sleep(0.25)
                continue
            if isinstance(exc, httpx.TimeoutException):
                raise EngineError("internal", "Upstream page fetch timed out.", status_code=504)
            raise EngineError(
                "not_found", f"Could not reach URL ({type(exc).__name__}).", status_code=502
            )

    raise EngineError("not_found", "Too many redirects while fetching URL.", status_code=502)


async def _fetch_same_origin_stylesheets(
    client: httpx.AsyncClient,
    page_url: str,
    html_str: str,
    account: Optional[AccountInput],
) -> list[str]:
    """Fetch up to 2 small same-origin stylesheets so external CSS hiding (e.g. white text) is caught."""
    if len(html_str) > 180_000:
        return []
    hrefs = find_stylesheet_links(html_str, max_links=2)
    if not hrefs:
        return []

    same_urls: list[str] = []
    for h in hrefs:
        full_css_url = urljoin(page_url, h)
        if full_css_url.startswith(("http://", "https://")) and same_origin(page_url, full_css_url):
            same_urls.append(full_css_url)

    if not same_urls:
        return []

    async def _get_one(css_url: str) -> str:
        """Fetch a single same-origin stylesheet up to 48 KB with a short timeout."""
        try:
            _, st, ct, data, truncated = await fetch_raw_url(
                client,
                css_url,
                account=account,
                max_bytes=49152,
                timeout_sec=1.5,
            )
            if st == 200 and not truncated and ("css" in ct or "text" in ct or not ct):
                return data.decode("utf-8", errors="replace")
        except Exception:
            pass
        return ""

    results = await asyncio.gather(*(_get_one(u) for u in same_urls))
    return [r for r in results if r]


def _scrub_plain_text(raw_text: str) -> tuple[str, list[WarningItem]]:
    """Strip zero-width characters and planted injection lines from plain-text or JSON responses."""
    warnings: list[WarningItem] = []
    cleaned, _ = strip_zero_width(raw_text)
    kept: list[str] = []
    removed = 0
    for ln in cleaned.splitlines():
        if any(pat.search(ln) for _, pat in INJECTION_PATTERNS):
            removed += 1
            continue
        kept.append(ln)
    if removed:
        warnings.append(
            WarningItem(
                code="injection",
                detail=f"Removed {removed} planted instruction line(s) from text source.",
            )
        )
    return "\n".join(kept), warnings


async def load_and_parse_page(
    client: httpx.AsyncClient,
    cache: AsyncPageCache,
    url: str,
    account: Optional[AccountInput] = None,
) -> ParsedPage:
    """Fetch, sanitize, slice, and cache a URL (HTML, PDF, or plain text), coalescing concurrent requests."""
    norm_url = validate_http_url(url, allow_private=True)

    async def _loader() -> ParsedPage:
        """Inner cache-miss loader that fetches raw bytes and routes them to the right parser."""
        final_url, status, ctype, body, truncated = await fetch_raw_url(
            client, norm_url, account=account
        )

        if status in (404, 410):
            raise EngineError("not_found", f"Upstream returned HTTP {status}.", status_code=404)

        if status in (401, 403) and len(body.strip()) < 200:
            raise EngineError("blocked", f"Upstream blocked access (HTTP {status}).", status_code=403)

        if status >= 500:
            raise EngineError(
                "internal", f"Upstream server error (HTTP {status}).", status_code=502
            )

        mime = ctype.split(";")[0].strip()
        if any(mime.startswith(pref) for pref in UNSUPPORTED_MIME_PREFIXES) and not body.startswith(
            b"%PDF-"
        ):
            raise EngineError("unsupported", f"Unsupported content type: {mime}", status_code=415)

        page_warnings: list[WarningItem] = []
        if status in (401, 403):
            page_warnings.append(
                WarningItem(
                    code="login_required",
                    detail=f"Page returned HTTP {status}; content may require authentication.",
                )
            )
        if truncated:
            page_warnings.append(
                WarningItem(
                    code="partial",
                    detail="Page exceeded maximum byte budget and was truncated.",
                )
            )

        is_pdf = (
            mime == "application/pdf"
            or body.startswith(b"%PDF-")
            or final_url.lower().endswith(".pdf")
        )
        title = final_url
        date: Optional[str] = None
        is_outdated = False
        slices: list[ParsedSlice] = []

        if is_pdf:
            fallback_name = urlparse(final_url).path.rsplit("/", 1)[-1] or "PDF Document"
            title, date, slices, pdf_warns = parse_pdf_bytes(body, fallback_title=fallback_name)
            page_warnings.extend(pdf_warns)
        elif mime in ("text/plain", "text/markdown", "application/json") or mime.endswith("+json"):
            text = body.decode("utf-8", errors="replace")
            clean_txt, txt_warns = _scrub_plain_text(text)
            page_warnings.extend(txt_warns)
            fallback_name = urlparse(final_url).path.rsplit("/", 1)[-1] or "Document"
            title = fallback_name
            slices = slice_plain_text(clean_txt, page_title=title)
        else:
            charset = "utf-8"
            m_cs = re.search(r"charset=([a-zA-Z0-9._-]+)", ctype)
            if m_cs:
                charset = m_cs.group(1)
            try:
                html_str = body.decode(charset, errors="replace")
            except LookupError:
                html_str = body.decode("utf-8", errors="replace")

            extra_css = await _fetch_same_origin_stylesheets(
                client, final_url, html_str, account=account
            )
            san = sanitize_html(html_str, extra_css_texts=extra_css)

            # Soft-200 login gate recovery: if page returned 200 OK with "Sign in to view replies"
            # and caller supplied login_url + username/password (e.g. account.cookie was stale/empty),
            # perform fresh login once and re-fetch!
            if (
                any(w.code == "login_required" for w in san.warnings)
                and account is not None
                and account.login_url.strip()
                and (account.username or account.password)
                and same_origin(final_url, account.login_url)
            ):
                await auth_sessions.perform_login_if_needed(
                    client, final_url, account, force=True
                )
                final_url2, status2, ctype2, body2, _ = await fetch_raw_url(
                    client, norm_url, account=account
                )
                if status2 == 200 and len(body2) > 0:
                    html_str2 = body2.decode("utf-8", errors="replace")
                    san2 = sanitize_html(html_str2, extra_css_texts=extra_css)
                    if not any(w.code == "login_required" for w in san2.warnings) or len(body2) > len(body):
                        final_url = final_url2
                        san = san2

            title = san.title
            date = san.date
            is_outdated = san.is_outdated
            page_warnings.extend(san.warnings)
            slices = slice_soup(san.soup, page_title=title)

        if not slices:
            empty_msg = "(Page contained no extractable visible content.)"
            slices = [
                ParsedSlice(
                    slice_id="s001-empty",
                    kind="section",
                    title=title[:160] or "Empty page",
                    breadcrumb=title or "Empty page",
                    tokens=estimate_tokens(empty_msg),
                    content=empty_msg,
                )
            ]

        slice_map = {s.slice_id: s for s in slices}
        return ParsedPage(
            url=norm_url,
            final_url=final_url,
            title=title,
            date=date,
            is_outdated=is_outdated,
            slices=slices,
            slice_map=slice_map,
            warnings=page_warnings,
        )

    return await cache.get_or_load(norm_url, account, _loader)
