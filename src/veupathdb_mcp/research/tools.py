"""The served research tools, capped to what a model reads.

A search answers with a ranked index. The leading results carry their text;
the rest carry the identity that reaches the full record again.
"""

from __future__ import annotations

from veupathdb_mcp.research.citations import (
    Citation,
    LiteratureFilters,
    LiteratureOutputOptions,
    LiteratureSort,
    LiteratureSource,
)
from veupathdb_mcp.research.literature.full_text import FullTextPaperService
from veupathdb_mcp.research.literature.processing import (
    EnrichedPaper,
    LiteratureSearchResponse,
)
from veupathdb_mcp.research.literature.search import LiteratureSearchService
from veupathdb_mcp.research.models import (
    LiteratureSearchOut,
    PaperOut,
    ReadPaperOut,
    SourceRef,
    SourceStatus,
    WebResultOut,
    WebSearchOut,
)
from veupathdb_mcp.research.settings import get_research_settings
from veupathdb_mcp.research.text import truncate_text
from veupathdb_mcp.research.web.search import (
    WebSearchResponse,
    WebSearchResult,
    WebSearchService,
)

# A claim is grounded on the leading results, which keep their text. The rest
# are an index: enough to judge, and enough to ask for again.
LEADING_RESULTS = 3
LEADING_CHARS = 600
INDEXED_CHARS = 200

DEFAULT_OUTPUT_OPTIONS = LiteratureOutputOptions()
DEFAULT_FILTERS = LiteratureFilters()

_WEB_GUIDANCE = (
    "Ranked most relevant first. Only the first "
    f"{LEADING_RESULTS} carry the page text; the rest carry the url that "
    "holds it."
)
_WEB_NOTHING_FOUND = (
    "The engines answered and found no page for this query. A shorter query of "
    "two or three terms finds more; a site name in it narrows what any engine indexes."
)
# A host prefixes the served tool names, so no guidance names a tool.
_LITERATURE_GUIDANCE = (
    "Ranked most relevant first. Only the first "
    f"{LEADING_RESULTS} carry the abstract. For a paper further down, search "
    "again for its title or its DOI with limit 1."
)


def _source_failure_sentence(statuses: list[SourceStatus]) -> str:
    """Name the sources that did not answer, so a thin result set reads as one."""
    silent = [status.source for status in statuses if status.error]
    if not silent:
        return ""
    return (
        f"These sources did not answer: {', '.join(silent)}. Repeat the search "
        "with source set to one of them to read it alone."
    )


_INDEXED_SOURCES = ("europepmc", "pubmed")


def _indexed_sources_quiet_sentence(statuses: list[SourceStatus]) -> str:
    """Explain strict-AND behavior when Europe PMC or PubMed returned nothing."""
    by_source = {status.source: status for status in statuses}
    indexed = [by_source[name] for name in _INDEXED_SOURCES if name in by_source]
    quiet = indexed and all(s.results == 0 and not s.error for s in indexed)
    if not quiet:
        return ""
    return (
        "Europe PMC and PubMed returned nothing for this query because they AND "
        "every term. Try a shorter query of 3-5 terms on one gene or topic, or "
        "join alternative genes with OR (for example, 'Plasmodium falciparum "
        "(CyRPA OR MSP5) vaccine')."
    )


def _text_at(rank: int, *values: str | None) -> str:
    """The first value with text in it, cut to what this rank is worth."""
    limit = LEADING_CHARS if rank < LEADING_RESULTS else INDEXED_CHARS
    for value in values:
        cut = truncate_text(value, limit)
        if cut:
            return cut
    return ""


def _sources(citations: list[Citation]) -> list[SourceRef]:
    """One source per citation that names a url. A citation without one is skipped."""
    return [
        SourceRef(id=citation.id, url=citation.url, title=citation.title)
        for citation in citations
        if citation.url
    ]


def _web_result(rank: int, item: WebSearchResult) -> WebResultOut:
    return WebResultOut(
        title=item.title,
        url=item.url,
        snippet=_text_at(rank, item.summary, item.snippet),
    )


def _paper(rank: int, paper: EnrichedPaper) -> PaperOut:
    return PaperOut(
        title=paper.title,
        year=paper.year,
        journal=paper.journal_title,
        authors=paper.authors,
        doi=paper.doi,
        pmid=paper.pmid,
        pmcid=paper.pmcid,
        url=paper.url,
        abstract=_text_at(rank, paper.abstract, paper.snippet),
    )


def _web_guidance(response: WebSearchResponse) -> str:
    if response.results:
        return _WEB_GUIDANCE
    if response.error is None and response.search_diagnostics.engines:
        return _WEB_NOTHING_FOUND
    return ""


def _web_out(response: WebSearchResponse) -> WebSearchOut:
    return WebSearchOut(
        query=response.query,
        results=[_web_result(i, item) for i, item in enumerate(response.results)],
        sources=_sources(list(response.citations)),
        search_diagnostics=response.search_diagnostics,
        guidance=_web_guidance(response),
        error=response.error,
    )


def _literature_out(response: LiteratureSearchResponse) -> LiteratureSearchOut:
    sentences = [
        _LITERATURE_GUIDANCE if response.results else "",
        _source_failure_sentence(response.sources_status),
        _indexed_sources_quiet_sentence(response.sources_status),
    ]
    return LiteratureSearchOut(
        query=response.query,
        results=[_paper(i, paper) for i, paper in enumerate(response.results)],
        sources=_sources(list(response.citations)),
        sources_status=response.sources_status,
        guidance=" ".join(sentence for sentence in sentences if sentence),
    )


async def web_search(
    query: str,
    limit: int = 5,
    include_summary: bool = True,
    summary_max_chars: int = 600,
) -> WebSearchOut:
    """Search the open web and return ranked results with their sources.

    Args:
        query: Web search query.
        limit: Max number of results (1-10).
        include_summary: If true, fetch each result page to extract a short
            summary when the search engine's snippet is unhelpful.
        summary_max_chars: Max characters of per-result summary to include.
    """
    settings = get_research_settings()
    service = WebSearchService(
        timeout_seconds=settings.timeout_seconds,
        searxng_url=settings.searxng_url,
    )
    response = await service.search(
        query,
        limit=limit,
        include_summary=include_summary,
        summary_max_chars=summary_max_chars,
    )
    return _web_out(response)


async def literature_search(
    query: str,
    limit: int = 8,
    sort: LiteratureSort = "relevance",
    source: LiteratureSource = "all",
    output_options: LiteratureOutputOptions = DEFAULT_OUTPUT_OPTIONS,
    filters: LiteratureFilters = DEFAULT_FILTERS,
) -> LiteratureSearchOut:
    """Search scientific literature and return ranked papers with their sources.

    PubMed and Europe PMC implicitly AND every term, so keep queries focused on
    one gene or topic (3-5 terms) or join alternative genes with OR.

    Args:
        query: Literature search query.
        limit: Max number of results (1-25).
        sort: Sort order: relevance (default) or newest.
        source: One literature API, or all of them together (default).
        output_options: Output formatting options.
        filters: Filters applied to the results after retrieval.
    """
    settings = get_research_settings()
    service = LiteratureSearchService(
        timeout_seconds=settings.timeout_seconds,
        max_retries=settings.max_retries,
    )
    response = await service.search(
        query,
        source=source,
        limit=limit,
        sort=sort,
        options=output_options,
        filters=filters,
    )
    return _literature_out(response)


async def read_paper(
    identifier: str,
    sections: list[str] | None = None,
    query: str | None = None,
    max_chars: int = 12000,
) -> ReadPaperOut:
    """Read open-access full text and structured sections of a paper by DOI, PMID, PMCID, or article URL.

    Uses Europe PMC open-access XML when indexed and falls back to open-access
    article HTML. Paywalled or anti-bot blocked papers return their honest
    access status plus any available abstract.

    Args:
        identifier: Paper DOI, PMID, PMCID (e.g. PMC5809496), or article URL.
        sections: Optional section names or types to return (for example,
            ['methods', 'results', 'tables', 'data availability']).
        query: Optional focus keywords to rank sections and extract matching
            passages within max_chars.
        max_chars: Maximum characters of section text to return (1000-24000).
    """
    settings = get_research_settings()
    service = FullTextPaperService(timeout_seconds=settings.timeout_seconds)
    return await service.read(
        identifier,
        sections=sections,
        query=query,
        max_chars=max_chars,
    )
