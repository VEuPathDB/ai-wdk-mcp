"""Text normalization, fuzzy ranking, filtering, and page summary extraction."""

import asyncio
import html
import ipaddress
import re
import socket
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Literal
from urllib.parse import parse_qs, unquote, urlparse

import httpx
from rapidfuzz import fuzz
from veupathdb import get_logger

from veupathdb_mcp.research.citations import LiteratureFilters
from veupathdb_mcp.research.literature.papers import ParsedPaper

logger = get_logger(__name__)

_ELLIPSIS = "..."


@dataclass
class LiteratureItemContext:
    """Fields extracted from a literature result for filter evaluation."""

    title: str
    authors: list[str] | None
    year: int | None
    doi: str | None
    pmid: str | None
    journal: str | None


# Paragraphs shorter than this are navigation or footer text, not content.
_MIN_PARAGRAPH_LENGTH = 60

BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0.0.0 Safari/537.36"
)


_BOOLEAN_QUERY_TOKENS = frozenset({"AND", "OR", "NOT"})
_RELAX_FILLER_TOKENS = frozenset(
    {
        "analysis",
        "analyses",
        "candidate",
        "candidates",
        "gene",
        "genes",
        "novel",
        "potential",
        "protein",
        "proteins",
        "review",
        "reviews",
        "study",
        "studies",
    }
)
_MIN_QUERY_TOKENS = 2
_STRICT_RELAX_THRESHOLD = 5


def _has_structured_syntax(query: str) -> bool:
    if any(ch in query for ch in ('"', "(", ")", "[", "]")):
        return True
    return any(tok in _BOOLEAN_QUERY_TOKENS for tok in query.split())


def dedupe_query_terms(query: str) -> str:
    """Collapse case-insensitive duplicate plain words while keeping query order."""
    if _has_structured_syntax(query):
        return query
    seen: set[str] = set()
    kept: list[str] = []
    for token in query.split():
        key = token.casefold()
        if key not in seen:
            seen.add(key)
            kept.append(token)
    return " ".join(kept)


def relax_strict_query(query: str) -> str | None:
    """Drop generic filler words from over-long plain strict-AND queries."""
    if _has_structured_syntax(query):
        return None
    tokens = query.split()
    if len(tokens) <= _STRICT_RELAX_THRESHOLD:
        return None
    kept = [tok for tok in tokens if tok.casefold() not in _RELAX_FILLER_TOKENS]
    if len(kept) < _MIN_QUERY_TOKENS or len(kept) == len(tokens):
        return None
    return " ".join(kept)


def has_search_terms(query: str) -> bool:
    """A query names a term when it holds a letter or a digit."""
    return any(ch.isalnum() for ch in query)


def norm_text(value: str | None) -> str:
    """Normalize text for comparison."""
    return (value or "").strip().lower()


def limit_authors(authors: list[str] | None, max_authors: int) -> list[str] | None:
    """Limit the author list. A max of -1 means no limit."""
    cleaned = [author for author in authors or [] if author.strip()]
    if not cleaned:
        return None
    if max_authors == -1 or len(cleaned) <= max_authors:
        return cleaned
    n = int(max_authors)
    return ["et al."] if n <= 0 else [*cleaned[:n], "et al."]


def truncate_text(text: str | None, max_chars: int) -> str | None:
    """Cut text to max_chars, the ellipsis included, and mark it as cut."""
    t = (text or "").strip()
    if not t:
        return None
    if len(t) <= max_chars:
        return t
    return t[: max_chars - len(_ELLIPSIS)].rstrip() + _ELLIPSIS


def strip_tags(text: str) -> str:
    """Remove HTML tags and normalize whitespace."""
    cleaned = re.sub(r"<[^>]+>", " ", text)
    cleaned = html.unescape(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def decode_ddg_redirect(href: str) -> str:
    """Decode a DuckDuckGo redirect URL to its target URL."""
    h = (href or "").strip()
    if not h:
        return h
    if h.startswith("//"):
        h = "https:" + h
    result = h
    try:
        u = urlparse(h)
        if "duckduckgo.com" in (u.netloc or "") and u.path.startswith("/l/"):
            targets = parse_qs(u.query or "").get("uddg") or []
            if targets and targets[0]:
                result = unquote(targets[0])
    except (ValueError, TypeError, KeyError) as exc:
        logger.debug("Failed to decode DDG redirect URL", error=str(exc))
    return result


def norm_for_match(text: str | None) -> str:
    """Normalize text for fuzzy matching."""
    return re.sub(r"\s+", " ", (text or "").lower()).strip()


def fallback_ratio(a: str, b: str) -> float:
    """Return a similarity ratio from 0 to 100 using SequenceMatcher."""
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio() * 100.0


def fuzzy_score(query: str, text: str) -> float:
    """Score the fuzzy similarity between a query and a text."""
    q = norm_for_match(query)
    t = norm_for_match(text)
    if not q or not t:
        return 0.0
    try:
        return float(fuzz.token_set_ratio(q, t))
    except (ValueError, TypeError) as exc:
        logger.debug("rapidfuzz unavailable, using fallback ratio", error=str(exc))
        return fallback_ratio(q, t)


_MIN_ABSTRACT_SCORE_LEN = 40


def describing_abstract(paper: ParsedPaper) -> str:
    """The abstract when it describes the work, else empty.

    A venue name or the title standing in for the abstract describes nothing,
    however long it is.
    """
    abstract = (paper.abstract or paper.snippet or "").strip()
    stands_in = {
        (paper.journal_title or "").strip().casefold(),
        paper.title.strip().casefold(),
    }
    if len(abstract) < _MIN_ABSTRACT_SCORE_LEN or abstract.casefold() in stands_in:
        return ""
    return abstract


def rerank_score(query: str, paper: ParsedPaper) -> tuple[float, dict[str, float]]:
    """Score a literature result and return the score with its breakdown."""
    title = paper.title
    abstract = describing_abstract(paper)
    journal = paper.journal_title or ""
    title_s = fuzzy_score(query, title)
    abs_s = fuzzy_score(query, abstract) if abstract else 0.0
    journal_s = fuzzy_score(query, journal) if journal else 0.0
    score = 0.70 * title_s + 0.28 * abs_s + 0.02 * journal_s
    return score, {"title": title_s, "abstract": abs_s, "journal": journal_s}


def passes_filters(item: LiteratureItemContext, filters: LiteratureFilters) -> bool:
    """Report whether a literature result passes every filter."""
    year_ok = (
        filters.year_from is None
        or (item.year is not None and item.year >= filters.year_from)
    ) and (
        filters.year_to is None
        or (item.year is not None and item.year <= filters.year_to)
    )
    doi_ok = not filters.require_doi or bool((item.doi or "").strip())
    exact_ok = (
        filters.doi_equals is None
        or norm_text(item.doi) == norm_text(filters.doi_equals)
    ) and (
        filters.pmid_equals is None
        or norm_text(item.pmid) == norm_text(filters.pmid_equals)
    )
    needle_author = (
        norm_text(filters.author_includes)
        if filters.author_includes is not None
        else None
    )
    haystack = " ".join(norm_text(a) for a in (item.authors or []))
    text_ok = (
        (
            filters.title_includes is None
            or norm_text(filters.title_includes) in norm_text(item.title)
        )
        and (
            filters.journal_includes is None
            or norm_text(filters.journal_includes) in norm_text(item.journal)
        )
        and (needle_author is None or needle_author in haystack)
    )
    return year_ok and doi_ok and exact_ok and text_ok


def dedupe_key(paper: ParsedPaper) -> str:
    """Build a deduplication key for a literature result.

    Key priority is pmid, then doi, then url, then title and year.
    """
    for prefix, value in [("pmid", paper.pmid), ("doi", paper.doi), ("url", paper.url)]:
        if value and value.strip():
            return f"{prefix}:{value.strip().lower()}"
    return f"title:{norm_text(paper.title)}|year:{paper.year}"


_HEAD_LIMIT = 32 * 1024

_META_PATTERNS = [
    re.compile(
        r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']+)["\']',
        re.IGNORECASE,
    ),
    re.compile(
        r'<meta[^>]+property=["\']og:description["\'][^>]+content=["\']([^"\']+)["\']',
        re.IGNORECASE,
    ),
    re.compile(
        r'<meta[^>]+name=["\']twitter:description["\'][^>]+content=["\']([^"\']+)["\']',
        re.IGNORECASE,
    ),
]


def _extract_meta_description(text: str) -> str | None:
    """Return the first meta description that matches a known pattern."""
    for pat in _META_PATTERNS:
        m = pat.search(text)
        if m:
            return strip_tags(m.group(1)) or None
    return None


def _extract_best_paragraph(text: str) -> str | None:
    """Return the longest non-boilerplate ``<p>`` content."""
    paras = re.findall(r"<p[^>]*>(.*?)</p>", text, flags=re.IGNORECASE | re.DOTALL)
    best: str | None = None
    for p in paras:
        txt = strip_tags(p)
        low = txt.lower()
        if len(txt) < _MIN_PARAGRAPH_LENGTH:
            continue
        if "toggle navigation" in low or "main navigation" in low:
            continue
        if best is None or len(txt) > len(best):
            best = txt
    return best


_MAX_REDIRECTS = 5


async def _addresses(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(
        host, port, type=socket.SOCK_STREAM
    )
    return [str(info[4][0]) for info in infos]


_EMBEDS_IPV4 = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("::/96"),
)


def _is_global(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and any(
        address in network for network in _EMBEDS_IPV4
    ):
        embedded = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
        return address.is_global and embedded.is_global
    return address.is_global


async def _public_address(url: httpx.URL) -> str | None:
    """The one address the request may go to, or None when any address is not public."""
    if url.scheme not in ("http", "https") or not url.host:
        return None
    port = url.port or (443 if url.scheme == "https" else 80)
    try:
        found = [ipaddress.ip_address(url.host)]
    except ValueError:
        found = [ipaddress.ip_address(a) for a in await _addresses(url.host, port)]
    if not found or not all(_is_global(address) for address in found):
        return None
    return str(found[0])


async def _read_public_page(
    client: httpx.AsyncClient, url: httpx.URL
) -> tuple[str, bool] | None:
    """The page's head, following redirects only to public addresses."""
    for _ in range(_MAX_REDIRECTS + 1):
        address = await _public_address(url)
        if address is None:
            return None
        client.cookies.clear()
        async with client.stream(
            "GET",
            url.copy_with(host=address),
            headers={
                "Referer": "https://duckduckgo.com/",
                "Host": url.netloc.decode(),
                "Connection": "close",
            },
            extensions={"sni_hostname": url.host},
            follow_redirects=False,
        ) as resp:
            if resp.is_redirect:
                url = url.join(resp.headers["location"])
                continue
            resp.raise_for_status()
            buf = ""
            async for chunk in resp.aiter_text():
                buf += chunk
                if "</head>" in buf.lower():
                    return buf, True
                if len(buf) >= _HEAD_LIMIT:
                    break
            return buf, False
    return None


async def fetch_page_summary(
    client: httpx.AsyncClient, url: str | None, *, max_chars: int
) -> str | None:
    """Fetch a web page and extract a short text summary.

    Reading stops at the end of the head element or at the byte limit.
    Meta descriptions take priority over the longest paragraph. A page that
    cannot be read carries no summary, so one refusal never ends a search.
    """
    u = (url or "").strip()
    is_skippable = not u or u.lower().endswith(".pdf") or "scholar.google." in u
    if is_skippable:
        return None

    try:
        page = await _read_public_page(client, httpx.URL(u))
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, TypeError, OSError) as exc:
        logger.debug("Failed to fetch page for summary extraction", error=str(exc))
        return None
    if page is None:
        return None
    buf, head_closed = page
    search_region = buf[: buf.lower().find("</head>") + 7] if head_closed else buf
    desc = _extract_meta_description(search_region)
    text = desc or _extract_best_paragraph(buf)
    return truncate_text(text, max_chars)


PageFailureReason = Literal[
    "",
    "non_public_address",
    "paywalled",
    "publisher_blocked",
    "unsupported_content_type",
    "http_error",
    "too_many_redirects",
]

_MAX_BODY_BYTES = 512 * 1024
_TEXTUAL_CONTENT_TYPES = frozenset(
    {
        "text/html",
        "application/xhtml+xml",
        "text/plain",
        "application/xml",
        "text/xml",
    }
)
_ANTIBOT_MARKERS = (
    "cf-challenge",
    "just a moment...",
    "attention required! | cloudflare",
    "enable javascript and cookies",
    "verify you are human",
)


@dataclass(frozen=True, slots=True)
class PublicPageFetch:
    """Result of a bounded, SSRF-guarded HTTP GET for a textual page."""

    ok: bool
    final_url: str
    status_code: int | None = None
    content_type: str = ""
    body: str = ""
    failure_reason: PageFailureReason = ""


_PAYWALL_STATUSES = frozenset({401, 402})
_BLOCKED_STATUSES = frozenset({403, 429})
_HTTP_ERROR_MIN = 400


def _status_failure(status_code: int) -> PageFailureReason:
    if status_code in _PAYWALL_STATUSES:
        return "paywalled"
    if status_code in _BLOCKED_STATUSES:
        return "publisher_blocked"
    if status_code >= _HTTP_ERROR_MIN:
        return "http_error"
    return ""


def _is_textual_response(url: httpx.URL, content_type: str) -> bool:
    if content_type:
        return content_type in _TEXTUAL_CONTENT_TYPES
    return not str(url).lower().endswith(".pdf")


async def _read_bounded_body(resp: httpx.Response, *, max_bytes: int) -> str:
    chunks: list[bytes] = []
    total = 0
    async for chunk in resp.aiter_bytes():
        remaining = max_bytes - total
        if remaining <= 0:
            break
        piece = chunk[:remaining]
        chunks.append(piece)
        total += len(piece)
        if total >= max_bytes:
            break
    encoding = resp.encoding or "utf-8"
    return b"".join(chunks).decode(encoding, errors="replace")


def _classify_response_body(
    final_url: str,
    status_code: int,
    content_type: str,
    body: str,
) -> PublicPageFetch:
    low = body.casefold()
    if any(marker in low for marker in _ANTIBOT_MARKERS):
        return PublicPageFetch(
            ok=False,
            final_url=final_url,
            status_code=status_code,
            content_type=content_type,
            failure_reason="publisher_blocked",
        )
    return PublicPageFetch(
        ok=True,
        final_url=final_url,
        status_code=status_code,
        content_type=content_type,
        body=body,
    )


async def _fetch_hop(
    client: httpx.AsyncClient, url: httpx.URL, address: str, *, max_bytes: int
) -> tuple[httpx.URL | None, PublicPageFetch | None]:
    client.cookies.clear()
    async with client.stream(
        "GET",
        url.copy_with(host=address),
        headers={
            "User-Agent": BROWSER_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Host": url.netloc.decode(),
            "Connection": "close",
        },
        extensions={"sni_hostname": url.host},
        follow_redirects=False,
    ) as resp:
        if resp.is_redirect:
            location = resp.headers.get("location")
            if not location:
                return None, PublicPageFetch(
                    ok=False,
                    final_url=str(url),
                    status_code=resp.status_code,
                    failure_reason="http_error",
                )
            return url.join(location), None
        failure = _status_failure(resp.status_code)
        if failure:
            return None, PublicPageFetch(
                ok=False,
                final_url=str(url),
                status_code=resp.status_code,
                failure_reason=failure,
            )
        content_type = (
            resp.headers.get("content-type", "").split(";")[0].strip().casefold()
        )
        if not _is_textual_response(url, content_type):
            return None, PublicPageFetch(
                ok=False,
                final_url=str(url),
                status_code=resp.status_code,
                content_type=content_type,
                failure_reason="unsupported_content_type",
            )
        body = await _read_bounded_body(resp, max_bytes=max_bytes)
        return None, _classify_response_body(
            str(url), resp.status_code, content_type, body
        )


async def read_public_body(
    client: httpx.AsyncClient,
    url: str | None,
    *,
    max_bytes: int = _MAX_BODY_BYTES,
) -> PublicPageFetch:
    """Fetch a public textual page across at most ``_MAX_REDIRECTS`` hops."""
    trimmed = (url or "").strip()
    if not trimmed:
        return PublicPageFetch(
            ok=False, final_url="", failure_reason="non_public_address"
        )
    try:
        current = httpx.URL(trimmed)
        for _ in range(_MAX_REDIRECTS + 1):
            address = await _public_address(current)
            if address is None:
                return PublicPageFetch(
                    ok=False,
                    final_url=str(current),
                    failure_reason="non_public_address",
                )
            next_url, result = await _fetch_hop(
                client, current, address, max_bytes=max_bytes
            )
            if result is not None:
                return result
            if next_url is None:
                return PublicPageFetch(
                    ok=False, final_url=str(current), failure_reason="http_error"
                )
            current = next_url
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, TypeError, OSError) as exc:
        logger.debug("Public body fetch failed", url=trimmed, error=str(exc))
        return PublicPageFetch(ok=False, final_url=trimmed, failure_reason="http_error")
    return PublicPageFetch(
        ok=False, final_url=trimmed, failure_reason="too_many_redirects"
    )
