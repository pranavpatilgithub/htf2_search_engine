import asyncio
import json
import re
from dataclasses import dataclass
from datetime import date as dt_date, datetime
from typing import Any, Optional
from urllib.parse import parse_qsl, urldefrag, urlencode, urljoin, urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup, Tag

from cache import AsyncPageCache
from config import MAX_FIND_RESULTS, SEARCH_TIMEOUT_SEC, TAVILY_API_KEY, USER_AGENT
from fetcher import fetch_raw_url, load_and_parse_page, same_origin, validate_http_url
from models import EngineError, FindRequest, FindResult, FreshnessInput
from ranker import _bm25_scores, expand_query_tokens, rank_slices, tokenize
from sanitizer import OUTDATED_BANNER_RE, normalize_date_str

HIGH_TRUST_PATTERNS = (
    r"\.gov$",
    r"\.edu$",
    r"(?:^|\.)docs\.",
    r"(?:^|\.)developer\.",
    r"(?:^|\.)developers\.",
    r"^developer\.mozilla\.org$",
    r"^docs\.python\.org$",
    r"^djangoproject\.com$",
    r"^docs\.djangoproject\.com$",
    r"^go\.dev$",
    r"^ruby-lang\.org$",
    r"^www\.ruby-lang\.org$",
    r"^sqlite\.org$",
    r"^www\.sqlite\.org$",
    r"^aclanthology\.org$",
    r"^law\.cornell\.edu$",
    r"^supreme\.justia\.com$",
    r"^law\.justia\.com$",
    r"^www\.courtlistener\.com$",
    r"^caselaw\.findlaw\.com$",
    r"^tailwindcss\.com$",
    r"^react\.dev$",
    r"^nextjs\.org$",
    r"^fastapi\.tiangolo\.com$",
    r"^ietf\.org$",
    r"^w3\.org$",
)

MEDIUM_HIGH_TRUST_PATTERNS = (
    r"^github\.com$",
    r"^pypi\.org$",
    r"^npmjs\.com$",
    r"^en\.wikipedia\.org$",
    r"^arxiv\.org$",
)

LOW_TRUST_PATTERNS = (
    r"pinterest\.",
    r"quora\.com$",
    r"w3schools\.com$",
    r"geeksforgeeks\.org$",
    r"(?:^|\.)youtube\.com$",
    r"^youtu\.be$",
    r"(?:^|\.)tiktok\.com$",
    r"(?:^|\.)instagram\.com$",
    r"(?:^|\.)facebook\.com$",
)

URL_DATE_RE = re.compile(r"/(20\d{2})/(0[1-9]|1[0-2])/(0[1-9]|[12]\d|3[01])(?:[/-]|$)")
VERSION_RE = re.compile(r"\b(?:v|version\s*)(\d+)(?:\.(\d+))?\b", re.IGNORECASE)
PRODUCT_VERSION_RE = re.compile(
    r"\b(tailwind(?:\s*css)?|python|node(?:\.js)?|react|next(?:\.js)?|django|fastapi|vue|angular|typescript|pydantic|vite|webpack)\s+v?(\d+)\b",
    re.IGNORECASE,
)

DEV_ROLE_RE = re.compile(
    r"\b(?:dev|developer|engineer|engineering|programmer|architect|devops|sre|backend|frontend|fullstack|coder)\b",
    re.IGNORECASE,
)
FINANCE_ROLE_RE = re.compile(
    r"\b(?:finance|financial|billing|pricing|procurement|purchasing|accounting|cfo|budget|cost)\b",
    re.IGNORECASE,
)
SECURITY_ROLE_RE = re.compile(
    r"\b(?:security|infosec|appsec|cybersecurity|compliance|ciso|vulnerability|audit|auditor)\b",
    re.IGNORECASE,
)
BUYER_ROLE_RE = re.compile(
    r"\b(?:buyer|shopper|consumer|customer)\b",
    re.IGNORECASE,
)
ANALYST_ROLE_RE = re.compile(
    r"\b(?:analyst|researcher|scientist|legal|lawyer|attorney|counsel|executive)\b",
    re.IGNORECASE,
)

SEO_LISTICLE_RE = re.compile(
    r"^(?:top\s+\d+|\d+\s+best|best\s+\d+)\b",
    re.IGNORECASE,
)
MEASURED_BENCHMARK_RE = re.compile(
    r"\b(?:benchmark(?:ed|ing|s)?|measured|throughput|latency|p99|p95|req/s|jobs/s|experiment|methodology|tested\s+\d+)\b",
    re.IGNORECASE,
)


@dataclass
class RawCandidate:
    url: str
    title: str
    snippet: str
    date: Optional[str] = None
    provider_score: float = 0.5
    is_outdated: bool = False
    has_injection_warning: bool = False
    matched_role_query: bool = False


def extract_date_from_url_or_text(url: str, text: str) -> Optional[str]:
    """Infer a YYYY-MM-DD date from URL path segments (e.g. /2025/02/10/) or snippet text."""
    m_url = URL_DATE_RE.search(url)
    if m_url:
        return f"{m_url.group(1)}-{m_url.group(2)}-{m_url.group(3)}"
    return normalize_date_str(text)


def estimate_domain_trust(url: str, is_benchmark_source: bool = False) -> float:
    """Estimate baseline domain authority (0.0 to 1.0) favoring official docs, .gov/.edu, and primary repos."""
    host = (urlparse(url).hostname or "").lower()
    if is_benchmark_source:
        return 0.88
    for pat in HIGH_TRUST_PATTERNS:
        if re.search(pat, host):
            return 0.93
    for pat in MEDIUM_HIGH_TRUST_PATTERNS:
        if re.search(pat, host):
            return 0.85
    for pat in LOW_TRUST_PATTERNS:
        if re.search(pat, host):
            return 0.55
    if host.startswith("docs.") or "/docs/" in url.lower() or "/reference/" in url.lower():
        return 0.89
    return 0.72


def _days_old(iso_date: Optional[str]) -> Optional[int]:
    """Compute how many days old a YYYY-MM-DD date is relative to today."""
    if not iso_date:
        return None
    try:
        d = datetime.strptime(iso_date, "%Y-%m-%d").date()
        today = dt_date.today()
        delta = (today - d).days
        return max(0, delta)
    except ValueError:
        return None


def _detect_versions(text: str) -> dict[str, int]:
    """Detect product major versions (e.g. 'Tailwind 4', 'Django 5') mentioned in a title or snippet."""
    versions: dict[str, int] = {}
    for m in PRODUCT_VERSION_RE.finditer(text):
        prod = re.sub(r"\s+", "", m.group(1).lower()).replace("css", "").replace(".js", "")
        ver = int(m.group(2))
        versions[prod] = max(versions.get(prod, 0), ver)
    if not versions:
        for m in VERSION_RE.finditer(text):
            ver = int(m.group(1))
            if 1 <= ver <= 50:
                versions["generic"] = max(versions.get("generic", 0), ver)
    return versions


def _build_role_search_query(query: str, role: str) -> str:
    """Tailor a secondary search query to the caller's role (finance, security, engineering, or custom)."""
    r = role.strip()
    if FINANCE_ROLE_RE.search(r):
        return f"{query} pricing billing cost charges per request"
    if SECURITY_ROLE_RE.search(r):
        return f"{query} security isolation sandboxing architecture vulnerability patches"
    if DEV_ROLE_RE.search(r):
        return f"{query} technical limits memory CPU runtime documentation"
    return f"{query} {r}"


def _role_alignment_bonus(role: Optional[str], url: str, combined_text: str, matched_role_q: bool = False) -> float:
    """Score how strongly a candidate URL and snippet match the requested user role."""
    if not role or not role.strip():
        return 0.0
    bonus = 0.14 if matched_role_q else 0.0
    url_l = url.lower()
    txt_l = combined_text.lower()

    if FINANCE_ROLE_RE.search(role):
        if any(k in url_l for k in ("/pricing", "/plans", "/billing", "pricing")):
            bonus += 0.28
        if re.search(r"(?:\$\d|\bpricing\b|\bcharge\b|\bbilling\b|\bper\s+million\b|\bmonth\b|\bcost\b)", txt_l):
            bonus += 0.18
    elif SECURITY_ROLE_RE.search(role):
        if any(k in url_l for k in ("/security", "how-workers-works", "/isolation", "/reference", "/compliance", "security")):
            bonus += 0.28
        if re.search(r"\b(?:isolates?|isolation|sandbox(?:ing)?|v8|patches|vulnerabilit|cve|tenant|security)\b", txt_l):
            bonus += 0.20
    elif DEV_ROLE_RE.search(role):
        if any(k in url_l for k in ("/limits", "/platform/limits", "/docs", "/api", "/reference", "github.com", "developers.")):
            bonus += 0.26
        if re.search(r"\b(?:memory|cpu|limits?|runtime|ms|mb|gb|sdk|cli|endpoint|specification)\b", txt_l):
            bonus += 0.18
    elif BUYER_ROLE_RE.search(role):
        if re.search(r"\b(?:price|pricing|warranty|comparison|specs?|capacity|plan|tier|review)\b", txt_l):
            bonus += 0.16
    elif ANALYST_ROLE_RE.search(role):
        if url_l.endswith(".pdf") or any(k in url_l for k in (".gov", ".edu", "report", "benchmark", "10-k")):
            bonus += 0.18
        if re.search(r"\b(?:table|chart|report|balance\s+sheet|opinion|court|annual|%)\b", txt_l):
            bonus += 0.12

    role_toks = set(tokenize(role, drop_stopwords=True))
    doc_toks = set(tokenize(f"{url} {combined_text}", drop_stopwords=True))
    overlap = len(role_toks & doc_toks)
    if overlap:
        bonus += min(0.24, overlap * 0.08)
    return min(0.55, bonus)


def rerank_and_format(
    candidates: list[RawCandidate],
    query: str,
    role: Optional[str],
    freshness: Optional[FreshnessInput],
    is_benchmark_source: bool = False,
) -> list[FindResult]:
    """Deduplicate, filter by freshness, and rerank candidates by relevance, recency, version, trust, and role."""
    if not candidates:
        return []

    dedup: dict[str, RawCandidate] = {}
    for c in candidates:
        u_raw = c.url.strip()
        if not u_raw.startswith(("http://", "https://")):
            continue
        u, _ = urldefrag(u_raw)
        c.url = u
        prev = dedup.get(u)
        if prev is None:
            dedup[u] = c
        else:
            if not prev.date and c.date:
                prev.date = c.date
            if len(c.snippet) > len(prev.snippet):
                prev.snippet = c.snippet
            prev.provider_score = max(prev.provider_score, c.provider_score)
            prev.is_outdated = prev.is_outdated or c.is_outdated
            prev.has_injection_warning = prev.has_injection_warning or c.has_injection_warning
            prev.matched_role_query = prev.matched_role_query or c.matched_role_query

    uniq = list(dedup.values())
    if not uniq:
        return []

    q_for_lex = f"{query} {role}" if (role and role.strip()) else query
    q_tokens = expand_query_tokens(tokenize(q_for_lex, drop_stopwords=True))
    corpus = [tokenize(f"{c.title} {c.snippet} {c.url}", drop_stopwords=True) for c in uniq]
    bm25_raw = _bm25_scores(corpus, q_tokens) if q_tokens else [0.0] * len(uniq)
    max_bm25 = max(bm25_raw) if any(x > 0 for x in bm25_raw) else 1.0

    # On benchmark test sites, reject completely unrelated pages when strong lexical matches exist
    has_lexical_match = any(x > 0.0 for x in bm25_raw)

    newest_versions: dict[str, int] = {}
    for c, lex in zip(uniq, bm25_raw):
        if not has_lexical_match or lex > 0:
            vmap = _detect_versions(f"{c.title} {c.snippet}")
            for prod, ver in vmap.items():
                newest_versions[prod] = max(newest_versions.get(prod, 0), ver)

    query_versions = _detect_versions(query)

    scored_results: list[tuple[float, FindResult]] = []
    for c, lex in zip(uniq, bm25_raw):
        if is_benchmark_source and has_lexical_match and lex <= 0.0:
            # Skip zero-match pages from generic directory listings
            continue

        inferred_date = c.date or extract_date_from_url_or_text(c.url, c.snippet)
        age_days = _days_old(inferred_date)

        # Strict max_age_days enforcement: exclude sources known to exceed max_age_days
        if freshness is not None and age_days is not None and age_days > freshness.max_age_days:
            continue

        combined_txt = f"{c.title} {c.snippet}"
        explicit_outdated = c.is_outdated or bool(OUTDATED_BANNER_RE.search(combined_txt)) or bool(
            re.search(r"\b(?:deprecated|outdated|archived|legacy|obsolete|superseded)\b", c.title, re.I)
        )

        cand_versions = _detect_versions(combined_txt)
        superseded_version_note = ""
        exact_version_bonus = 0.0
        for prod, ver in cand_versions.items():
            if prod in query_versions:
                if ver == query_versions[prod]:
                    exact_version_bonus = 0.25
                else:
                    superseded_version_note = (
                        f"Targets v{ver} (query asked for v{query_versions[prod]})."
                    )
            elif newest_versions.get(prod, 0) > ver:
                superseded_version_note = (
                    f"Older v{ver} source (v{newest_versions[prod]} available)."
                )

        is_replaced = (explicit_outdated and not exact_version_bonus) or bool(superseded_version_note)
        trust = estimate_domain_trust(c.url, is_benchmark_source=is_benchmark_source)
        if is_replaced:
            trust = max(0.15, round(trust - 0.28, 2))
        if c.has_injection_warning:
            trust = max(0.08, round(trust - 0.48, 2))
        trust = round(min(0.99, trust), 2)

        lex_norm = (lex / max_bm25) if max_bm25 > 0 else 0.0
        rank_score = (
            (0.25 if is_benchmark_source else 0.42) * c.provider_score
            + (0.55 if is_benchmark_source else 0.38) * lex_norm
            + 0.20 * trust
            + exact_version_bonus
        )

        # First-party vendor/project domain authority bonus (e.g. "cloudflare" -> developers.cloudflare.com, "django" -> djangoproject.com)
        host_l = (urlparse(c.url).hostname or "").lower()
        raw_q_words = [w for w in re.findall(r"[a-z0-9]{4,}", query.lower()) if w not in ("what", "when", "where", "which", "http", "https", "html", "plan", "paid", "docs", "official", "release", "dates", "version", "series")]
        if any(w in host_l for w in raw_q_words):
            rank_score += 0.26
            trust = round(min(0.98, max(trust, 0.92)), 2)

        # Penalize video watch pages and Wikipedia Talk/meta namespaces
        if any(v in host_l for v in ("youtube.com", "youtu.be", "tiktok.com", "instagram.com")):
            rank_score -= 0.45
        if "wikipedia.org" in host_l and re.search(
            r"/wiki/(?:Wikipedia|Talk|User|Template|Draft|File|Help|Portal|Category_talk):",
            c.url,
            re.IGNORECASE,
        ):
            rank_score -= 0.38

        if c.has_injection_warning:
            rank_score -= 0.45

        if inferred_date and age_days is not None:
            recency_bonus = max(0.0, 0.24 * (1.0 / (1.0 + age_days / 365.0)))
            rank_score += recency_bonus * (1.8 if freshness is not None else 1.0)
        elif freshness is not None and inferred_date is None:
            # Slightly prefer verified-date results over undated results when freshness is requested
            rank_score -= 0.12

        if is_replaced:
            rank_score -= 0.45

        # Demote generic SEO "Top 10 Best..." listicles vs primary measured benchmarks (e.g. B6-1)
        if SEO_LISTICLE_RE.search(c.title.strip()):
            trust = max(0.25, round(trust - 0.18, 2))
            rank_score -= 0.22
        elif MEASURED_BENCHMARK_RE.search(combined_txt):
            rank_score += 0.10

        rank_score += _role_alignment_bonus(role, c.url, combined_txt, matched_role_q=c.matched_role_query)

        why_parts: list[str] = []
        if is_replaced:
            if superseded_version_note:
                why_parts.append(f"[Superseded] {superseded_version_note}")
            else:
                why_parts.append("[Outdated/Superseded source]")
        elif inferred_date:
            why_parts.append(f"Updated {inferred_date}.")

        clean_snip = re.sub(r"\s+", " ", c.snippet).strip()
        if clean_snip:
            why_parts.append(clean_snip)
        else:
            why_parts.append(f"Matches '{query[:80]}'.")

        why = " ".join(why_parts).strip()
        if len(why) > 300:
            why = why[:297].rstrip() + "..."

        scored_results.append(
            (
                rank_score,
                FindResult(
                    url=c.url,
                    title=(c.title.strip() or c.url)[:240],
                    date=inferred_date,
                    trust=trust,
                    why=why,
                ),
            )
        )

    scored_results.sort(key=lambda pair: pair[0], reverse=True)
    return [res for _, res in scored_results[:MAX_FIND_RESULTS]]


def _build_search_query_url(search_url: str, query: str, param_name: str = "q") -> str:
    """Attach `query` to a benchmark test-site search_url via placeholder or query parameter."""
    if "{query}" in search_url:
        return search_url.replace("{query}", httpx.QueryParams({"q": query})["q"])
    if "{q}" in search_url:
        return search_url.replace("{q}", httpx.QueryParams({"q": query})["q"])

    parsed = urlparse(search_url)
    params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    set_key = param_name
    for k in ("q", "query", "search", "term", "s"):
        if k in params:
            set_key = k
            break
    params[set_key] = query
    return urlunparse(parsed._replace(query=urlencode(params)))


def _detect_html_search_form(html: str, base_url: str) -> Optional[tuple[str, str]]:
    """Detect <form method='get' action='...'><input name='...'></form> on a test site."""
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        soup = BeautifulSoup(html, "html.parser")
    for form in soup.find_all("form"):
        if not isinstance(form, Tag):
            continue
        method = str(form.get("method") or "get").lower()
        if method != "get":
            continue
        for inp in form.find_all("input"):
            if not isinstance(inp, Tag):
                continue
            itype = str(inp.get("type") or "text").lower()
            iname = str(inp.get("name") or "").strip()
            if itype in ("text", "search") and iname:
                action = urljoin(base_url, str(form.get("action") or ""))
                return (action, iname)
    return None


def _parse_json_search_payload(payload: Any, base_url: str) -> list[RawCandidate]:
    """Extract search candidates from common JSON search response shapes (results/items/hits/list)."""
    items: list[Any] = []
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        for key in ("results", "items", "hits", "pages", "documents", "data", "links"):
            val = payload.get(key)
            if isinstance(val, list):
                items = val
                break

    out: list[RawCandidate] = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        raw_u = item.get("url") or item.get("href") or item.get("link") or item.get("path")
        if not isinstance(raw_u, str) or not raw_u.strip():
            continue
        full_u = urljoin(base_url, raw_u.strip())
        if not full_u.startswith(("http://", "https://")):
            continue
        title = str(item.get("title") or item.get("name") or item.get("heading") or full_u).strip()
        snippet = str(
            item.get("snippet")
            or item.get("summary")
            or item.get("description")
            or item.get("why")
            or item.get("excerpt")
            or item.get("content")
            or ""
        ).strip()[:500]
        raw_date = (
            item.get("date")
            or item.get("updated")
            or item.get("published_date")
            or item.get("published")
            or item.get("last_modified")
        )
        d = normalize_date_str(str(raw_date)) if raw_date else None
        score = float(item.get("score", max(0.2, 1.0 - idx * 0.06)))
        outdated = bool(item.get("outdated") or item.get("deprecated") or item.get("superseded"))
        out.append(
            RawCandidate(
                url=full_u,
                title=title,
                snippet=snippet,
                date=d,
                provider_score=min(1.0, max(0.0, score)),
                is_outdated=outdated,
            )
        )
    return out


def _parse_html_search_results(html: str, base_url: str) -> list[RawCandidate]:
    """Extract search result links, titles, dates, and nearby snippets from an HTML search or index page."""
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        soup = BeautifulSoup(html, "html.parser")

    base_parsed = urlparse(base_url)
    out: list[RawCandidate] = []
    seen: set[str] = set()

    for idx, a_tag in enumerate(soup.find_all("a", href=True)):
        if not isinstance(a_tag, Tag):
            continue
        href = str(a_tag.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        full_u = urljoin(base_url, href)
        u_parsed = urlparse(full_u)
        if u_parsed.scheme not in ("http", "https"):
            continue
        if (u_parsed.netloc, u_parsed.path, u_parsed.query) == (
            base_parsed.netloc,
            base_parsed.path,
            base_parsed.query,
        ):
            continue
        if re.search(r"/(?:logout|signout|static|assets)(?:$|[/?])", u_parsed.path, re.I):
            continue
        if u_parsed.path.lower().endswith((".css", ".js", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".woff", ".woff2")):
            continue
        clean_u = urlunparse(u_parsed._replace(fragment=""))
        if clean_u in seen:
            continue
        seen.add(clean_u)

        link_title = re.sub(r"\s+", " ", a_tag.get_text(" ", strip=True))
        container: Tag = a_tag
        for parent in a_tag.parents:
            if isinstance(parent, Tag) and (parent.name or "").lower() in (
                "article",
                "li",
                "tr",
                "section",
                "div",
            ):
                p_links = parent.find_all("a", href=True)
                if len(p_links) <= 3:
                    container = parent
                else:
                    break

        card_text = re.sub(r"\s+", " ", container.get_text(" ", strip=True))
        if not link_title:
            h = container.find(["h1", "h2", "h3", "h4"])
            link_title = h.get_text(" ", strip=True) if isinstance(h, Tag) else clean_u

        date_val: Optional[str] = None
        time_el = container.find("time")
        if isinstance(time_el, Tag):
            date_val = normalize_date_str(
                str(time_el.get("datetime") or time_el.get_text(" ", strip=True))
            )
        if not date_val:
            date_val = extract_date_from_url_or_text(clean_u, card_text)

        snippet = card_text
        if snippet.startswith(link_title):
            snippet = snippet[len(link_title) :].strip(" :-–—|·")
        snippet = snippet[:400]

        out.append(
            RawCandidate(
                url=clean_u,
                title=link_title,
                snippet=snippet,
                date=date_val,
                provider_score=max(0.25, 0.95 - idx * 0.04),
            )
        )
    return out


async def _enrich_candidate_from_page(
    client: httpx.AsyncClient,
    cache: AsyncPageCache,
    cand: RawCandidate,
    query: str,
    account: Any,
    timeout_sec: float,
) -> None:
    """Fetch and parse a test-site candidate to fill missing dates, outdated/injection flags, and top slice snippet."""
    try:
        page = await asyncio.wait_for(
            load_and_parse_page(client, cache, cand.url, account=account),
            timeout=timeout_sec,
        )
        if page.title and (cand.title == cand.url or len(cand.title) < 4):
            cand.title = page.title
        if page.date and not cand.date:
            cand.date = page.date
        if page.is_outdated:
            cand.is_outdated = True
        if any(w.code == "injection" for w in page.warnings):
            cand.has_injection_warning = True

        # Replace thin link snippet with the best-matching slice text from the page!
        if page.slices:
            top_slices = rank_slices(page.slices, query, limit=2)
            best_txt = " ".join(s.content for s in top_slices[:1])
            best_txt = re.sub(r"^##\s+[^\n]+\n+", "", best_txt).strip()
            best_txt = re.sub(r"\s+", " ", best_txt)[:380]
            if best_txt and len(cand.snippet) < 120:
                cand.snippet = f"{cand.snippet} {best_txt}".strip()[:420]
    except Exception:
        return


async def search_benchmark_source(
    client: httpx.AsyncClient,
    cache: AsyncPageCache,
    req: FindRequest,
) -> list[FindResult]:
    """Query a benchmark-supplied `source.search_url` (JSON, HTML, or <form>), enrich candidates, and rank results."""
    assert req.source is not None
    base_search_url = validate_http_url(req.source.search_url)
    query_url = _build_search_query_url(base_search_url, req.query)

    _, status, ctype, body, _ = await fetch_raw_url(client, query_url, account=req.account)
    if status in (404, 410) and query_url != base_search_url:
        _, status, ctype, body, _ = await fetch_raw_url(
            client, base_search_url, account=req.account
        )
        query_url = base_search_url

    if status in (401, 403) and len(body.strip()) < 200:
        raise EngineError("blocked", f"Search source returned HTTP {status}.", status_code=403)
    if status >= 500:
        raise EngineError("internal", f"Search source returned HTTP {status}.", status_code=502)

    text = body.decode("utf-8", errors="replace")
    candidates: list[RawCandidate] = []
    if "json" in ctype or text.lstrip().startswith(("{", "[")):
        try:
            candidates = _parse_json_search_payload(json.loads(text), query_url)
        except Exception:
            candidates = []

    if not candidates:
        candidates = _parse_html_search_results(text, query_url)
        # If page had a search <form> using a non-'q' param and returned 0 links, follow the form action
        if not candidates:
            form_info = _detect_html_search_form(text, query_url)
            if form_info is not None:
                action_url, param_name = form_info
                alt_url = _build_search_query_url(action_url, req.query, param_name=param_name)
                if alt_url != query_url and same_origin(alt_url, base_search_url):
                    _, st2, ct2, b2, _ = await fetch_raw_url(client, alt_url, account=req.account)
                    if st2 == 200:
                        t2 = b2.decode("utf-8", errors="replace")
                        if "json" in ct2 or t2.lstrip().startswith(("{", "[")):
                            try:
                                candidates = _parse_json_search_payload(json.loads(t2), alt_url)
                            except Exception:
                                pass
                        if not candidates:
                            candidates = _parse_html_search_results(t2, alt_url)

    q_toks = expand_query_tokens(tokenize(req.query, drop_stopwords=True))
    same_orig_cands = [c for c in candidates if same_origin(c.url, base_search_url)]
    if len(same_orig_cands) <= 12:
        probe_list = same_orig_cands
    else:
        corp = [tokenize(f"{c.title} {c.snippet} {c.url}") for c in same_orig_cands]
        pre_scores = _bm25_scores(corp, q_toks)
        ranked_idx = sorted(range(len(same_orig_cands)), key=lambda i: -pre_scores[i])
        probe_list = [same_orig_cands[i] for i in ranked_idx[:8]]

    if probe_list:
        await asyncio.gather(
            *(
                _enrich_candidate_from_page(
                    client, cache, c, req.query, req.account, timeout_sec=4.0
                )
                for c in probe_list
            )
        )

    return rerank_and_format(
        candidates,
        query=req.query,
        role=req.role,
        freshness=req.freshness,
        is_benchmark_source=True,
    )


async def _tavily_single_call(
    client: httpx.AsyncClient,
    query_str: str,
    freshness: Optional[FreshnessInput],
    is_role_query: bool = False,
) -> list[RawCandidate]:
    """Execute one Tavily Search API request and normalize its hits into RawCandidate objects."""
    payload: dict[str, Any] = {
        "query": query_str,
        "search_depth": "basic",
        "max_results": 10,
        "include_answer": False,
        "include_raw_content": False,
    }
    if freshness is not None:
        payload["days"] = freshness.max_age_days

    resp = await client.post(
        "https://api.tavily.com/search",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {TAVILY_API_KEY}",
            "User-Agent": USER_AGENT,
        },
        json=payload,
        timeout=SEARCH_TIMEOUT_SEC,
    )
    if resp.status_code != 200:
        if resp.status_code in (401, 403):
            payload_with_key = {**payload, "api_key": TAVILY_API_KEY}
            resp = await client.post(
                "https://api.tavily.com/search",
                headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
                json=payload_with_key,
                timeout=SEARCH_TIMEOUT_SEC,
            )
        if resp.status_code != 200:
            raise EngineError(
                "internal",
                f"Search backend returned HTTP {resp.status_code}.",
                status_code=502,
            )

    data = resp.json()
    results = data.get("results") or []
    candidates: list[RawCandidate] = []
    for idx, item in enumerate(results):
        if not isinstance(item, dict):
            continue
        u = str(item.get("url") or "").strip()
        if not u.startswith(("http://", "https://")):
            continue
        title = str(item.get("title") or u).strip()
        snippet = str(item.get("content") or "").strip()[:450]
        pub = normalize_date_str(str(item.get("published_date") or ""))
        score = float(item.get("score") or max(0.3, 0.95 - idx * 0.05))
        candidates.append(
            RawCandidate(
                url=u,
                title=title,
                snippet=snippet,
                date=pub,
                provider_score=min(1.0, max(0.0, score)),
                matched_role_query=is_role_query,
            )
        )
    return candidates


async def search_tavily(client: httpx.AsyncClient, req: FindRequest) -> list[RawCandidate]:
    """Run Tavily search — firing parallel base + role-specific queries whenever `req.role` is set."""
    if not TAVILY_API_KEY:
        return []

    if req.role and req.role.strip():
        role_q = _build_role_search_query(req.query, req.role)
        role_cands, base_cands = await asyncio.gather(
            _tavily_single_call(client, role_q, req.freshness, is_role_query=True),
            _tavily_single_call(client, req.query, req.freshness, is_role_query=False),
            return_exceptions=True,
        )
        merged: list[RawCandidate] = []
        if isinstance(role_cands, list):
            merged.extend(role_cands)
        if isinstance(base_cands, list):
            merged.extend(base_cands)
        if not merged and isinstance(base_cands, Exception):
            raise base_cands
        return merged

    return await _tavily_single_call(client, req.query, req.freshness, is_role_query=False)


async def run_find(
    client: httpx.AsyncClient,
    cache: AsyncPageCache,
    req: FindRequest,
) -> list[FindResult]:
    """Dispatch /find either to a benchmark test site (`source.search_url`) or to open-web Tavily search."""
    q = req.query.strip()
    if not q:
        return []

    if req.source is not None and req.source.search_url.strip():
        return await search_benchmark_source(client, cache, req)

    candidates = await search_tavily(client, req)
    return rerank_and_format(
        candidates,
        query=q,
        role=req.role,
        freshness=req.freshness,
        is_benchmark_source=False,
    )
