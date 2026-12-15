"""Open-access paper full-text lookup and structured section extraction."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Protocol, cast
from urllib.parse import unquote

import httpx
from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import ParseError, fromstring
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from veupathdb import get_logger

from veupathdb_mcp.research.citations import Citation, _new_citation_id, _now_iso
from veupathdb_mcp.research.literature.clients._base import API_USER_AGENT, decoded_body
from veupathdb_mcp.research.literature.papers import OpenAlexRawWork
from veupathdb_mcp.research.models import (
    PaperAccessStatus,
    PaperSectionOut,
    ReadPaperOut,
    SourceRef,
)
from veupathdb_mcp.research.settings import DEFAULT_TIMEOUT_SECONDS
from veupathdb_mcp.research.text import (
    PageFailureReason,
    read_public_body,
    strip_tags,
    truncate_text,
)

logger = get_logger(__name__)

_DEFAULT_MAX_CHARS = 12000
_MIN_MAX_CHARS = 1000
_MAX_MAX_CHARS = 24000
_MIN_HTML_BODY_CHARS = 500
_MIN_CLIP_CHARS = 200
_MAX_TABLE_ROWS = 200
_MIN_QUERY_TERM_LEN = 2

_PMCID_RE = re.compile(r"\b(PMC\d+)\b", re.IGNORECASE)
_DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s?#]+)", re.IGNORECASE)
_PMID_RE = re.compile(r"^(?:pmid:\s*)?(\d{5,10})$", re.IGNORECASE)

_SKIP_XML_TAGS = frozenset({"ref-list", "ack", "fn-group", "glossary"})
_SKIP_HTML_HEADINGS = frozenset(
    {
        "references",
        "bibliography",
        "acknowledgments",
        "acknowledgements",
        "author contributions",
        "conflicts of interest",
        "conflict of interest",
        "competing interests",
        "funding",
        "copyright",
        "metrics",
        "ethics",
        "ethics approval",
        "ethics statement",
        "consent for publication",
    }
)

_VALUABLE_BACK_TYPES = frozenset(
    {
        "data-availability",
        "supplementary-material",
        "code-availability",
        "additional-information",
        "availability",
        "associated-data",
    }
)
_VALUABLE_BACK_MARKERS = (
    "data availability",
    "availability of data",
    "code availability",
    "data deposition",
    "associated data",
    "supplementary",
    "supplemental",
    "supporting information",
    "additional file",
)

_DATA_AVAILABILITY_ALIASES = (
    "data availability",
    "availability of data",
    "data-availability",
    "code availability",
    "data deposition",
    "data sharing",
    "associated data",
    "associated-data",
    "accession",
)

_SECTION_ALIASES: dict[str, tuple[str, ...]] = {
    "abstract": ("abstract", "summary"),
    "introduction": ("intro", "background", "introduction"),
    "data_availability": _DATA_AVAILABILITY_ALIASES,
    "data availability": _DATA_AVAILABILITY_ALIASES,
    "supplementary": (
        "supplementary",
        "supplemental",
        "supporting information",
        "additional file",
        "supplementary-material",
    ),
    "methods": (
        "method",
        "methods",
        "materials",
        "methodology",
        "experimental",
        "patients",
    ),
    "results": ("result", "results", "findings"),
    "discussion": ("discussion", "conclusion", "conclusions"),
    "tables": ("table", "tables"),
}

_HTML_STRIP_BLOCKS = re.compile(
    r"<(script|style|noscript|nav|header|footer|aside|form|svg)\b[^>]*>.*?</\1>",
    re.IGNORECASE | re.DOTALL,
)
_HTML_HEADING_RE = re.compile(
    r"<h([1-4])\b[^>]*>(.*?)</h\1>", re.IGNORECASE | re.DOTALL
)
_HTML_BLOCK_RE = re.compile(
    r"<(p|li|table)\b[^>]*>(.*?)</\1>", re.IGNORECASE | re.DOTALL
)
_HTML_CAPTION_RE = re.compile(
    r"<caption\b[^>]*>(.*?)</caption>", re.IGNORECASE | re.DOTALL
)
_HTML_TR_RE = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.IGNORECASE | re.DOTALL)
_HTML_CELL_RE = re.compile(r"<t[hd]\b[^>]*>(.*?)</t[hd]>", re.IGNORECASE | re.DOTALL)
_MULTI_SPACE_RE = re.compile(r"\s+")


class _XmlNode(Protocol):
    """Structural interface over parsed JATS XML elements."""

    tag: str
    text: str | None
    tail: str | None

    def get(self, key: str, default: str = "") -> str: ...

    def iter(self, tag: str | None = None) -> Iterator[_XmlNode]: ...

    def find(self, path: str) -> _XmlNode | None: ...

    def findall(self, path: str) -> list[_XmlNode]: ...

    def __iter__(self) -> Iterator[_XmlNode]: ...


@dataclass(frozen=True, slots=True)
class ParsedPaperId:
    """Normalized identifiers parsed from a user/model paper reference."""

    raw: str
    pmcid: str | None = None
    pmid: str | None = None
    doi: str | None = None
    url: str | None = None


@dataclass(slots=True)
class _PaperMetadata:
    """Resolved bibliographic metadata and candidate OA endpoints."""

    title: str = ""
    year: int | None = None
    journal: str | None = None
    authors: list[str] = field(default_factory=list)
    doi: str | None = None
    pmid: str | None = None
    pmcid: str | None = None
    abstract: str | None = None
    is_open_access: str | None = None
    canonical_url: str | None = None
    metadata_source: str = ""
    oa_html_urls: list[str] = field(default_factory=list)


class _EpmcFullTextUrl(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    availability_code: str | None = Field(None, alias="availabilityCode")
    document_style: str | None = Field(None, alias="documentStyle")
    site: str | None = None
    url: str | None = None


class _EpmcFullTextUrlList(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    full_text_url: list[_EpmcFullTextUrl] = Field(
        default_factory=list, alias="fullTextUrl"
    )


class _EpmcHit(BaseModel):
    model_config = ConfigDict(
        extra="ignore", coerce_numbers_to_str=False, populate_by_name=True
    )

    title: str = ""
    pub_year: int | None = Field(None, alias="pubYear")
    doi: str | None = None
    pmid: str | None = None
    pmcid: str | None = None
    author_string: str | None = Field(None, alias="authorString")
    journal_title: str | None = Field(None, alias="journalTitle")
    abstract_text: str | None = Field(None, alias="abstractText")
    is_open_access: str | None = Field(None, alias="isOpenAccess")
    full_text_url_list: _EpmcFullTextUrlList | None = Field(
        None, alias="fullTextUrlList"
    )

    @field_validator("pub_year", mode="before")
    @classmethod
    def _coerce_year(cls, value: object) -> int | None:
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, str):
            trimmed = value.strip()
            return int(trimmed) if trimmed.isdigit() else None
        return None


class _EpmcResultList(BaseModel):
    model_config = ConfigDict(extra="ignore")
    result: list[_EpmcHit] = Field(default_factory=list)


class _EpmcSearchEnvelope(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)
    result_list: _EpmcResultList = Field(
        default_factory=_EpmcResultList, alias="resultList"
    )


class _OAOpenAccessInfo(BaseModel):
    model_config = ConfigDict(extra="ignore")
    is_oa: bool = False
    oa_url: str | None = None


class _OAIds(BaseModel):
    model_config = ConfigDict(extra="ignore")
    doi: str | None = None
    pmid: str | None = None
    pmcid: str | None = None


class _OpenAlexFullWork(OpenAlexRawWork):
    ids: _OAIds | None = None
    open_access: _OAOpenAccessInfo | None = None


def _normalize_pmcid(raw: str | None) -> str | None:
    """Normalize a bare PMC numeric or PMC-prefixed URL/ID to ``PMC<digits>``."""
    trimmed = (raw or "").strip()
    if not trimmed:
        return None
    pmc_match = _PMCID_RE.search(trimmed)
    if pmc_match:
        return pmc_match.group(1).upper()
    digits_match = re.search(r"/pmc/articles/(\d+)/?$", trimmed, re.IGNORECASE)
    if digits_match:
        return f"PMC{digits_match.group(1)}"
    return None


def _clean_doi(candidate: str) -> str:
    cleaned = unquote(candidate).strip().rstrip(".,;)]}>")
    for suffix in ("/full", "/pdf"):
        if cleaned.lower().endswith(suffix):
            cleaned = cleaned[: -len(suffix)]
    return cleaned


def parse_paper_identifier(raw: str) -> ParsedPaperId:
    """Extract normalized PMCID, DOI, PMID, and URL from a paper identifier."""
    trimmed = raw.strip()
    if not trimmed:
        return ParsedPaperId(raw="")
    low = trimmed.lower()
    if low.startswith(("http://", "https://")):
        pmcid_match = _PMCID_RE.search(trimmed)
        doi_match = _DOI_RE.search(trimmed)
        return ParsedPaperId(
            raw=trimmed,
            pmcid=pmcid_match.group(1).upper() if pmcid_match else None,
            doi=_clean_doi(doi_match.group(1)) if doi_match else None,
            url=trimmed,
        )
    stripped = re.sub(r"^(?:doi|pmcid|pmc)\s*:\s*", "", trimmed, flags=re.IGNORECASE)
    pmcid_match = _PMCID_RE.fullmatch(stripped)
    if pmcid_match:
        return ParsedPaperId(raw=trimmed, pmcid=pmcid_match.group(1).upper())
    pmid_match = _PMID_RE.fullmatch(stripped)
    if pmid_match:
        return ParsedPaperId(raw=trimmed, pmid=pmid_match.group(1))
    doi_match = _DOI_RE.search(stripped)
    if doi_match:
        return ParsedPaperId(raw=trimmed, doi=_clean_doi(doi_match.group(1)))
    return ParsedPaperId(raw=trimmed)


def _epmc_query(parsed: ParsedPaperId) -> str | None:
    if parsed.pmcid:
        return f"PMCID:{parsed.pmcid}"
    if parsed.pmid:
        return f"EXT_ID:{parsed.pmid} AND SRC:MED"
    if parsed.doi:
        return f'DOI:"{parsed.doi}"'
    return None


def _add_unique_url(target: list[str], candidate: str | None) -> None:
    cleaned = (candidate or "").strip()
    if (
        cleaned
        and cleaned.lower().startswith(("http://", "https://"))
        and not cleaned.lower().endswith(".pdf")
        and cleaned not in target
    ):
        target.append(cleaned)


def _apply_epmc_hit(meta: _PaperMetadata, hit: _EpmcHit) -> None:
    meta.title = strip_tags(hit.title) or meta.title
    meta.year = hit.pub_year if hit.pub_year is not None else meta.year
    if hit.journal_title and hit.journal_title.strip():
        meta.journal = hit.journal_title.strip()
    if hit.author_string and not meta.authors:
        meta.authors = [a.strip() for a in hit.author_string.split(",") if a.strip()]
    meta.doi = meta.doi or hit.doi
    meta.pmid = meta.pmid or hit.pmid
    meta.pmcid = meta.pmcid or (hit.pmcid.upper() if hit.pmcid else None)
    if hit.abstract_text:
        abstract = strip_tags(hit.abstract_text)
        if abstract:
            meta.abstract = abstract
            meta.metadata_source = meta.metadata_source or "europepmc_metadata"
    meta.is_open_access = hit.is_open_access or meta.is_open_access
    urls = hit.full_text_url_list.full_text_url if hit.full_text_url_list else []
    for entry in urls:
        is_oa_html = (entry.availability_code or "").upper() == "OA" and (
            entry.document_style or ""
        ).lower() == "html"
        if is_oa_html and entry.site != "Europe_PMC":
            _add_unique_url(meta.oa_html_urls, entry.url)


async def _lookup_epmc_metadata(
    client: httpx.AsyncClient, parsed: ParsedPaperId, meta: _PaperMetadata
) -> None:
    query = _epmc_query(parsed)
    if not query:
        return
    url = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
    params = {
        "query": query,
        "format": "json",
        "pageSize": "1",
        "resultType": "core",
    }
    try:
        resp = await client.get(url, params=params, follow_redirects=True)
        resp.raise_for_status()
        payload = decoded_body("EuropePMC", resp)
        envelope = _EpmcSearchEnvelope.model_validate(payload)
    except (httpx.HTTPError, ValidationError, ValueError, TypeError) as exc:
        logger.debug("Europe PMC metadata lookup skipped", error=str(exc))
        return
    if envelope.result_list.result:
        _apply_epmc_hit(meta, envelope.result_list.result[0])


async def _lookup_openalex_oa(client: httpx.AsyncClient, meta: _PaperMetadata) -> None:
    if meta.doi:
        url = f"https://api.openalex.org/works/https://doi.org/{meta.doi}"
    elif meta.pmid:
        url = f"https://api.openalex.org/works/pmid:{meta.pmid}"
    else:
        return
    try:
        resp = await client.get(url, follow_redirects=True)
        resp.raise_for_status()
        work = _OpenAlexFullWork.model_validate(decoded_body("OpenAlex", resp))
    except (httpx.HTTPError, ValidationError, ValueError, TypeError) as exc:
        logger.debug("OpenAlex OA lookup skipped", error=str(exc))
        return
    _apply_openalex_work(meta, work)


def _apply_openalex_work(meta: _PaperMetadata, work: _OpenAlexFullWork) -> None:
    parsed_work = work.to_parsed_paper()
    meta.title = meta.title or parsed_work.title
    if meta.year is None:
        meta.year = parsed_work.year
    meta.doi = meta.doi or parsed_work.doi
    meta.journal = meta.journal or parsed_work.journal_title
    meta.authors = meta.authors or parsed_work.authors
    if not meta.abstract and parsed_work.abstract:
        meta.abstract = parsed_work.abstract
        meta.metadata_source = meta.metadata_source or "openalex_metadata"
    if not meta.pmcid:
        meta.pmcid = _normalize_pmcid(work.ids.pmcid if work.ids else None)
    if work.open_access and work.open_access.is_oa:
        meta.is_open_access = meta.is_open_access or "Y"
        _add_unique_url(meta.oa_html_urls, work.open_access.oa_url)
        if not meta.pmcid:
            meta.pmcid = _normalize_pmcid(work.open_access.oa_url)
    loc = work.primary_location
    if loc and loc.is_oa:
        meta.is_open_access = meta.is_open_access or "Y"
        _add_unique_url(meta.oa_html_urls, loc.landing_page_url)


def _pubmed_year(article: _XmlNode) -> int | None:
    year_el = article.find(".//JournalIssue/PubDate/Year")
    if year_el is not None:
        text = _element_text(year_el)
        if text.isdigit():
            return int(text)
    medline_el = article.find(".//JournalIssue/PubDate/MedlineDate")
    if medline_el is not None:
        match = re.search(r"\b(19\d{2}|20\d{2})\b", _element_text(medline_el))
        if match:
            return int(match.group(1))
    return None


def _pubmed_text(article: _XmlNode, path: str) -> str:
    node = article.find(path)
    return _element_text(node) if node is not None else ""


def _pubmed_authors(article: _XmlNode) -> list[str]:
    names: list[str] = []
    for author in article.findall(".//Article/AuthorList/Author"):
        last = author.find("LastName")
        fore = author.find("ForeName")
        if fore is None:
            fore = author.find("Initials")
        joined = " ".join(
            part
            for part in (
                _element_text(fore) if fore is not None else "",
                _element_text(last) if last is not None else "",
            )
            if part
        )
        if joined:
            names.append(joined)
    return names


def _apply_pubmed_ids(article: _XmlNode, meta: _PaperMetadata) -> None:
    for aid in article.findall(".//PubmedData/ArticleIdList/ArticleId"):
        kind = aid.get("IdType", "").lower()
        val = _element_text(aid)
        if kind == "doi" and val and not meta.doi:
            meta.doi = _clean_doi(val)
        elif kind == "pmc" and val and not meta.pmcid:
            meta.pmcid = _normalize_pmcid(val)


def _pubmed_abstract(article: _XmlNode) -> str | None:
    parts: list[str] = []
    for sec in article.findall(".//Article/Abstract/AbstractText"):
        body = _element_text(sec)
        if not body:
            continue
        label = sec.get("Label", "").strip()
        parts.append(f"{label}: {body}" if label else body)
    return " ".join(parts) if parts else None


def _parse_pubmed_article(xml_text: str, meta: _PaperMetadata) -> None:
    """Populate missing metadata and abstract from PubMed ``efetch`` XML."""
    try:
        root = cast("_XmlNode", fromstring(xml_text))
    except (ParseError, DefusedXmlException, ValueError, TypeError) as exc:
        logger.debug("PubMed XML parse skipped", error=str(exc))
        return
    article = root.find(".//PubmedArticle")
    if article is None:
        return
    meta.title = meta.title or _pubmed_text(article, ".//Article/ArticleTitle")
    if meta.year is None:
        meta.year = _pubmed_year(article)
    meta.journal = meta.journal or (
        _pubmed_text(article, ".//Article/Journal/Title") or None
    )
    meta.authors = meta.authors or _pubmed_authors(article)
    _apply_pubmed_ids(article, meta)
    if not meta.abstract and (abstract := _pubmed_abstract(article)):
        meta.abstract = abstract
        meta.metadata_source = meta.metadata_source or "pubmed_metadata"


async def _lookup_pubmed_metadata(
    client: httpx.AsyncClient, meta: _PaperMetadata
) -> None:
    if not meta.pmid:
        return
    needs_meta = (
        not meta.title
        or (not meta.abstract and not meta.pmcid)
        or (not meta.pmcid and not meta.doi)
    )
    if not needs_meta:
        return
    url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
    try:
        resp = await client.get(
            url,
            params={"db": "pubmed", "id": meta.pmid, "retmode": "xml"},
            follow_redirects=True,
        )
        resp.raise_for_status()
        body = resp.text or ""
    except httpx.HTTPError as exc:
        logger.debug("PubMed efetch lookup skipped", pmid=meta.pmid, error=str(exc))
        return
    _parse_pubmed_article(body, meta)


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _clean_line(text: str) -> str:
    return _MULTI_SPACE_RE.sub(" ", text).strip()


def _element_text(node: _XmlNode, *, skip_tags: frozenset[str] = frozenset()) -> str:
    parts: list[str] = []

    def _walk(elem: _XmlNode) -> None:
        tag = _local_tag(elem.tag)
        if tag in skip_tags:
            return
        if elem.text:
            parts.append(elem.text)
        for child in elem:
            _walk(child)
            if child.tail:
                parts.append(child.tail)

    _walk(node)
    return _clean_line(" ".join(parts))


def _is_valuable_back_block(block_type: str, heading: str) -> bool:
    norm_type = block_type.strip().casefold().replace("_", "-")
    if norm_type in _VALUABLE_BACK_TYPES:
        return True
    low_heading = heading.casefold()
    return any(marker in low_heading for marker in _VALUABLE_BACK_MARKERS)


def _format_table_lines(header: str, rows: list[list[str]]) -> list[str]:
    lines: list[str] = []
    if header:
        lines.append(f"Table: {header}")
    non_empty = [row for row in rows if any(row)]
    lines.extend(
        "| " + " | ".join(cells) + " |" for cells in non_empty[:_MAX_TABLE_ROWS]
    )
    if len(non_empty) > _MAX_TABLE_ROWS:
        lines.append(
            f"[Table truncated: showing {_MAX_TABLE_ROWS} of {len(non_empty)} rows]"
        )
    return lines


def _xml_table_lines(table_wrap: _XmlNode) -> list[str]:
    label = table_wrap.find("label")
    caption = table_wrap.find("caption")
    header_parts = [
        _element_text(item) for item in (label, caption) if item is not None
    ]
    header = " - ".join(part for part in header_parts if part)
    rows = [
        [
            _element_text(cell).replace("|", "/")
            for cell in row
            if _local_tag(cell.tag) in {"th", "td"}
        ]
        for row in table_wrap.iter("tr")
    ]
    return _format_table_lines(header, rows)


def _extract_nested_sec(node: _XmlNode, *, notes_only: bool) -> list[str]:
    sub_title = node.find("title")
    title_text = _element_text(sub_title) if sub_title is not None else ""
    if notes_only and not _is_valuable_back_block(
        node.get("notes-type", ""), title_text
    ):
        return []
    nested: list[str] = []
    if title_text:
        nested.append(f"### {title_text}")
    nested.extend(_extract_sec_paragraphs(node))
    return nested


def _extract_sec_paragraphs(sec: _XmlNode) -> list[str]:
    blocks: list[str] = []
    for child in sec:
        tag = _local_tag(child.tag)
        if tag in _SKIP_XML_TAGS or tag in {"title", "label"}:
            continue
        if tag in {"notes", "sec"}:
            blocks.extend(_extract_nested_sec(child, notes_only=tag == "notes"))
        elif tag == "table-wrap":
            blocks.extend(_xml_table_lines(child))
        else:
            line = _element_text(child, skip_tags=_SKIP_XML_TAGS)
            if line:
                blocks.append(line)
    return blocks


def _default_back_heading(block_type: str) -> str:
    norm = block_type.strip().casefold()
    if "data" in norm:
        return "Data Availability"
    if "suppl" in norm or "additional" in norm:
        return "Supplementary Material"
    return "Additional Notes"


def _collect_back_node(
    node: _XmlNode, out: list[PaperSectionOut], seen_texts: set[str]
) -> None:
    tag = _local_tag(node.tag)
    if tag not in {"sec", "notes"}:
        return
    block_type = (node.get("sec-type") or node.get("notes-type") or "").strip()
    title_el = node.find("title")
    heading = _element_text(title_el) if title_el is not None else ""
    if _is_valuable_back_block(block_type, heading):
        text = "\n".join(_extract_sec_paragraphs(node)).strip()
        if text and text not in seen_texts:
            seen_texts.add(text)
            sec_type = block_type.lower().replace("-", "_") or _infer_sec_type(heading)
            out.append(
                PaperSectionOut(
                    heading=heading or _default_back_heading(block_type),
                    sec_type=sec_type,
                    text=text,
                )
            )
        return
    if tag == "notes":
        for child in node:
            _collect_back_node(child, out, seen_texts)


def _collect_custom_meta(
    cm: _XmlNode, out: list[PaperSectionOut], seen_texts: set[str]
) -> None:
    meta_id = cm.get("id", "").strip()
    name_el = cm.find("meta-name")
    val_el = cm.find("meta-value")
    if val_el is None:
        return
    heading = _element_text(name_el) if name_el is not None else ""
    if not _is_valuable_back_block(meta_id, heading):
        return
    text = _element_text(val_el, skip_tags=_SKIP_XML_TAGS)
    if text and text not in seen_texts:
        seen_texts.add(text)
        out.append(
            PaperSectionOut(
                heading=heading or _default_back_heading(meta_id),
                sec_type=_infer_sec_type(heading) or meta_id.lower().replace("-", "_"),
                text=text,
            )
        )


def _extract_back_sections(root: _XmlNode) -> list[PaperSectionOut]:
    sections: list[PaperSectionOut] = []
    seen_texts: set[str] = set()
    for cm in root.findall(".//article-meta/custom-meta-group/custom-meta"):
        _collect_custom_meta(cm, sections, seen_texts)
    for note in root.findall(".//article-meta/notes"):
        _collect_back_node(note, sections, seen_texts)
    back = root.find(".//back")
    if back is not None:
        for child in back:
            _collect_back_node(child, sections, seen_texts)
    return sections


def _extract_body_sections(body: _XmlNode) -> list[PaperSectionOut]:
    sections: list[PaperSectionOut] = []
    for child in body:
        if _local_tag(child.tag) != "sec":
            continue
        raw_sec_type = child.get("sec-type", "").strip().lower()
        if raw_sec_type.replace("_", "-") in _SKIP_XML_TAGS:
            continue
        title_el = child.find("title")
        heading = _element_text(title_el) if title_el is not None else "Section"
        if heading.casefold() in _SKIP_HTML_HEADINGS:
            continue
        text = "\n".join(_extract_sec_paragraphs(child)).strip()
        if text:
            sections.append(
                PaperSectionOut(
                    heading=heading or "Section",
                    sec_type=raw_sec_type or _infer_sec_type(heading),
                    text=text,
                )
            )
    return sections


def extract_jats_sections(xml_text: str) -> list[PaperSectionOut]:
    """Parse JATS full-text XML into structured sections with tables and back-matter."""
    try:
        root = cast("_XmlNode", fromstring(xml_text))
    except ParseError, DefusedXmlException, ValueError:
        return []
    sections: list[PaperSectionOut] = []
    abstract = root.find(".//article-meta/abstract")
    if abstract is not None:
        abs_text = _element_text(abstract)
        if abs_text:
            sections.append(
                PaperSectionOut(heading="Abstract", sec_type="abstract", text=abs_text)
            )
    body = root.find(".//body")
    if body is not None:
        sections.extend(_extract_body_sections(body))
    sections.extend(_extract_back_sections(root))
    floats_tables = [
        line
        for wrap in root.findall(".//floats-group/table-wrap")
        for line in _xml_table_lines(wrap)
    ]
    if floats_tables:
        sections.append(
            PaperSectionOut(
                heading="Tables",
                sec_type="tables",
                text="\n".join(floats_tables),
            )
        )
    return sections


def _html_table_lines(table_html: str) -> list[str]:
    cap_match = _HTML_CAPTION_RE.search(table_html)
    header = _clean_line(strip_tags(cap_match.group(1))) if cap_match else ""
    rows = [
        [
            _clean_line(strip_tags(c)).replace("|", "/")
            for c in _HTML_CELL_RE.findall(row_html)
        ]
        for row_html in _HTML_TR_RE.findall(table_html)
    ]
    return _format_table_lines(header, rows)


def _extract_html_chunk_lines(chunk: str) -> list[str]:
    lines: list[str] = []
    for tag, body in _HTML_BLOCK_RE.findall(chunk):
        if tag.lower() == "table":
            lines.extend(_html_table_lines(body))
        else:
            cleaned = _clean_line(strip_tags(body))
            if cleaned and cleaned not in lines:
                lines.append(cleaned)
    return lines


def _infer_sec_type(heading: str) -> str:
    low = heading.casefold()
    for canonical, aliases in _SECTION_ALIASES.items():
        if any(alias in low for alias in aliases):
            return canonical
    return ""


def extract_html_sections(html_body: str) -> list[PaperSectionOut]:
    """Extract clean heading-delimited sections from an open-access HTML article."""
    cleaned = _HTML_STRIP_BLOCKS.sub(" ", html_body)
    matches = list(_HTML_HEADING_RE.finditer(cleaned))
    if not matches:
        lines = _extract_html_chunk_lines(cleaned)
        text = "\n".join(lines).strip()
        if len(text) < _MIN_HTML_BODY_CHARS:
            return []
        return [PaperSectionOut(heading="Article", sec_type="", text=text)]
    sections: list[PaperSectionOut] = []
    for idx, match in enumerate(matches):
        heading = _clean_line(strip_tags(match.group(2)))
        if not heading or heading.casefold() in _SKIP_HTML_HEADINGS:
            continue
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(cleaned)
        lines = _extract_html_chunk_lines(cleaned[start:end])
        text = "\n".join(lines).strip()
        if text:
            sections.append(
                PaperSectionOut(
                    heading=heading,
                    sec_type=_infer_sec_type(heading),
                    text=text,
                )
            )
    total_chars = sum(len(s.text) for s in sections)
    return sections if total_chars >= _MIN_HTML_BODY_CHARS else []


def _matches_section_request(section: PaperSectionOut, requested: list[str]) -> bool:
    heading = section.heading.casefold()
    sec_type = section.sec_type.casefold()
    for raw_token in requested:
        token = raw_token.strip().casefold()
        if not token:
            continue
        aliases = _SECTION_ALIASES.get(token, (token,))
        if any(alias in heading or alias in sec_type for alias in aliases):
            return True
    return False


def _query_terms(query: str | None) -> list[str]:
    if not query or not query.strip():
        return []
    return [
        t.casefold()
        for t in re.split(r"\W+", query.strip())
        if len(t) >= _MIN_QUERY_TERM_LEN
    ]


def _query_score(section: PaperSectionOut, terms: list[str]) -> int:
    haystack = f"{section.heading}\n{section.text}".casefold()
    return sum(haystack.count(term) for term in terms)


def _priority_key(section: PaperSectionOut) -> int:
    combined = f"{section.sec_type} {section.heading}".casefold()
    order = (
        "abstract",
        "data_availability",
        "data availability",
        "data-availability",
        "method",
        "material",
        "result",
        "table",
        "suppl",
        "discussion",
        "intro",
    )
    for idx, marker in enumerate(order):
        if marker in combined:
            return idx
    return len(order)


def _iter_blocks(text: str) -> Iterator[tuple[bool, str]]:
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if not line.strip():
            idx += 1
            continue
        has_rows_ahead = idx + 1 < len(lines) and lines[idx + 1].startswith("| ")
        if line.startswith("| ") or (line.startswith("Table: ") and has_rows_ahead):
            table_lines: list[str] = []
            if line.startswith("Table: "):
                table_lines.append(line)
                idx += 1
            while idx < len(lines) and lines[idx].startswith("| "):
                table_lines.append(lines[idx])
                idx += 1
            if idx < len(lines) and lines[idx].startswith("[Table truncated:"):
                table_lines.append(lines[idx])
                idx += 1
            yield True, "\n".join(table_lines)
        else:
            yield False, line
            idx += 1


def _extract_table_blocks(text: str) -> list[str]:
    return [block for is_table, block in _iter_blocks(text) if is_table]


def _collect_requested_tables(
    sections: list[PaperSectionOut], tokens: list[str]
) -> PaperSectionOut | None:
    seen: set[str] = set()
    all_blocks: list[str] = []
    for sec in sections:
        for block in _extract_table_blocks(sec.text):
            if block not in seen:
                seen.add(block)
                all_blocks.append(block)
    if not all_blocks:
        return None
    specific = [t for t in tokens if t not in {"table", "tables"}]
    if not specific:
        matched = all_blocks
    else:
        matched = [
            block
            for block in all_blocks
            if any(
                tok in block.splitlines()[0].casefold()
                or (not block.startswith("Table: ") and tok in block.casefold())
                for tok in specific
            )
        ]
    if not matched:
        return None
    return PaperSectionOut(
        heading="Tables",
        sec_type="tables",
        text="\n\n".join(matched),
    )


def _split_excerpt_blocks(text: str) -> list[str]:
    return [block for _, block in _iter_blocks(text)]


def _render_selected_blocks(blocks: list[str], selected: set[int]) -> str:
    indices = sorted(selected)
    parts: list[str] = []
    if indices[0] > 0:
        parts.append("[...]")
    prev: int | None = None
    for idx in indices:
        if prev is not None and idx > prev + 1:
            parts.append("[...]")
        parts.append(blocks[idx])
        prev = idx
    if indices[-1] < len(blocks) - 1:
        parts.append("[...]")
    return "\n".join(parts)


_ELLIPSIS_PREFIX = "[...] "
_MIN_WINDOW_CHARS = 10


def _window_single_block(block: str, terms: list[str], budget: int) -> str:
    lines = block.splitlines()
    prefix = ""
    body = block
    if lines and lines[0].startswith(("Table: ", "### ")) and len(lines) > 1:
        candidate_prefix = lines[0] + "\n"
        if len(candidate_prefix) < budget // 2:
            prefix = candidate_prefix
            body = "\n".join(lines[1:])
    avail = budget - len(prefix)
    low = body.casefold()
    hit_positions = [pos for t in terms if (pos := low.find(t)) >= 0]
    if not hit_positions:
        return truncate_text(block, budget) or block[:budget]
    first_hit = min(hit_positions)
    start = max(0, first_hit - avail // 3)
    if start > 0 and avail > _MIN_WINDOW_CHARS:
        slice_len = avail - len(_ELLIPSIS_PREFIX)
        end = min(len(body), start + slice_len)
        window = _ELLIPSIS_PREFIX + body[start:end].lstrip()
        return f"{prefix}{window}"[:budget]
    return f"{prefix}{body[:avail]}"[:budget]


def _score_excerpt_blocks(blocks: list[str], terms: list[str]) -> list[int]:
    scores: list[int] = []
    for block in blocks:
        low = block.casefold()
        distinct = sum(1 for t in terms if t in low)
        total = sum(low.count(t) for t in terms)
        scores.append(distinct * 3 + total)
    return scores


def _expand_neighbor_blocks(
    blocks: list[str], selected: set[int], ranked: list[int], budget: int
) -> set[int]:
    for idx in ranked:
        if idx not in selected:
            continue
        for neighbor in (idx - 1, idx + 1):
            if 0 <= neighbor < len(blocks) and neighbor not in selected:
                candidate = selected | {neighbor}
                if len(_render_selected_blocks(blocks, candidate)) <= budget:
                    selected = candidate
    return selected


def _extract_query_excerpt(text: str, terms: list[str], budget: int) -> str:
    blocks = _split_excerpt_blocks(text)
    if not blocks:
        return truncate_text(text, budget) or text[:budget]
    scores = _score_excerpt_blocks(blocks, terms)
    if max(scores) == 0:
        return truncate_text(text, budget) or text[:budget]
    ranked = [
        idx
        for idx, score in sorted(
            enumerate(scores), key=lambda pair: (-pair[1], pair[0])
        )
        if score > 0
    ]
    selected: set[int] = set()
    for idx in ranked:
        candidate = selected | {idx}
        if len(_render_selected_blocks(blocks, candidate)) <= budget:
            selected = candidate
    if not selected:
        return _window_single_block(blocks[ranked[0]], terms, budget)
    return _render_selected_blocks(
        blocks, _expand_neighbor_blocks(blocks, selected, ranked, budget)
    )


def _order_sections(
    sections: list[PaperSectionOut],
    *,
    requested: list[str] | None,
    query: str | None,
) -> list[PaperSectionOut]:
    if requested:
        non_table = [t for t in requested if "table" not in t.casefold()]
        table_tokens = [
            t.strip().casefold() for t in requested if "table" in t.casefold()
        ]
        selected = (
            [s for s in sections if _matches_section_request(s, non_table)]
            if non_table
            else []
        )
        if table_tokens:
            extracted_tables = _collect_requested_tables(sections, table_tokens)
            if extracted_tables is not None:
                selected.append(extracted_tables)
        return selected
    terms = _query_terms(query)
    if terms:
        scored = [(s, _query_score(s, terms)) for s in sections]
        matched = [
            s for s, score in sorted(scored, key=lambda pair: -pair[1]) if score > 0
        ]
        if matched:
            return matched
    return sorted(sections, key=_priority_key)


def select_paper_sections(
    sections: list[PaperSectionOut],
    *,
    requested: list[str] | None,
    query: str | None,
    max_chars: int,
) -> tuple[list[PaperSectionOut], bool]:
    """Select and budget paper sections within ``max_chars``."""
    budget = max(_MIN_MAX_CHARS, min(_MAX_MAX_CHARS, max_chars))
    terms = _query_terms(query)
    ordered = _order_sections(sections, requested=requested, query=query)
    if not ordered:
        return [], False
    kept: list[PaperSectionOut] = []
    used = 0
    truncated = len(ordered) < len(sections) and requested is None
    for sec in ordered:
        remaining = budget - used
        if remaining <= 0:
            truncated = True
            break
        if len(sec.text) <= remaining:
            kept.append(sec)
            used += len(sec.text)
            continue
        if remaining >= _MIN_CLIP_CHARS:
            clipped = (
                _extract_query_excerpt(sec.text, terms, remaining)
                if terms
                else (truncate_text(sec.text, remaining) or sec.text[:remaining])
            )
            kept.append(
                PaperSectionOut(
                    heading=sec.heading, sec_type=sec.sec_type, text=clipped
                )
            )
            truncated = True
            break
        truncated = True
        break
    return kept, truncated


def _canonical_url(meta: _PaperMetadata, parsed: ParsedPaperId) -> str | None:
    if meta.canonical_url:
        return meta.canonical_url
    if meta.pmcid:
        return f"https://europepmc.org/articles/{meta.pmcid}"
    if meta.doi:
        return f"https://doi.org/{meta.doi}"
    if meta.pmid:
        return f"https://pubmed.ncbi.nlm.nih.gov/{meta.pmid}/"
    return parsed.url


def _make_sources(
    meta: _PaperMetadata, url: str | None, *, status: PaperAccessStatus
) -> list[SourceRef]:
    if status == "not_found" or not url:
        return []
    cid = _new_citation_id("paper")
    Citation(
        id=cid,
        source="europepmc",
        title=meta.title or url,
        url=url,
        authors=meta.authors or None,
        year=meta.year,
        doi=meta.doi,
        pmid=meta.pmid,
        accessed_at=_now_iso(),
    )
    return [SourceRef(id=cid, url=url, title=meta.title or url)]


_UNAVAILABLE_GUIDANCE: dict[PaperAccessStatus, str] = {
    "paywalled": (
        "Full text is behind a publisher subscription wall, so only metadata "
        "and any available abstract are returned. Do not retry with web search; "
        "report the access boundary to the researcher."
    ),
    "publisher_blocked": (
        "The publisher site blocked automated full-text retrieval, and no open "
        "Europe PMC XML copy was available. Do not retry with web search; report "
        "the access boundary and rely only on the abstract shown here."
    ),
    "abstract_only": (
        "Open-access full text could not be retrieved from Europe PMC or the "
        "publisher page; only the abstract is returned."
    ),
    "not_found": "No record or open-access full text was found for that identifier.",
}


def _guidance_for_status(
    *,
    status: PaperAccessStatus,
    truncated: bool,
    requested_empty: bool,
    available_sections: list[str],
) -> str:
    if status != "full_text":
        return _UNAVAILABLE_GUIDANCE[status]
    if requested_empty:
        return (
            "No requested section matched. Available sections: "
            + ", ".join(available_sections)
            + ". Call again with one of those section names or omit sections."
        )
    if truncated:
        return (
            "Full text was trimmed to fit the character limit. Available "
            "sections: "
            + ", ".join(available_sections)
            + ". Pass sections (e.g. Methods, Results, Tables, or Data "
            "Availability) or a focused query to read more."
        )
    return "Full open-access text extracted cleanly."


def _classify_unavailable(
    meta: _PaperMetadata,
    reasons: Iterable[PageFailureReason],
) -> PaperAccessStatus:
    reason_set = set(reasons)
    if "publisher_blocked" in reason_set:
        return "publisher_blocked"
    if meta.is_open_access == "N" or "paywalled" in reason_set:
        return "paywalled"
    if meta.abstract:
        return "abstract_only"
    return "not_found"


async def _fetch_epmc_xml_sections(
    client: httpx.AsyncClient, pmcid: str | None
) -> list[PaperSectionOut]:
    if not pmcid:
        return []
    url = f"https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML"
    try:
        resp = await client.get(url, follow_redirects=True)
        resp.raise_for_status()
        body = resp.text or ""
    except httpx.HTTPError as exc:
        logger.debug("Europe PMC fullTextXML unavailable", pmcid=pmcid, error=str(exc))
        return []
    return extract_jats_sections(body)


async def _fetch_ncbi_pmc_xml_sections(
    client: httpx.AsyncClient, pmcid: str | None
) -> list[PaperSectionOut]:
    if not pmcid:
        return []
    url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
    try:
        resp = await client.get(
            url,
            params={"db": "pmc", "id": pmcid, "retmode": "xml"},
            follow_redirects=True,
        )
        resp.raise_for_status()
        body = resp.text or ""
    except httpx.HTTPError as exc:
        logger.debug("NCBI PMC efetch unavailable", pmcid=pmcid, error=str(exc))
        return []
    return extract_jats_sections(body)


async def _fetch_oa_html_sections(
    client: httpx.AsyncClient, candidate_urls: list[str]
) -> tuple[list[PaperSectionOut], str | None, list[PageFailureReason]]:
    reasons: list[PageFailureReason] = []
    for url in candidate_urls:
        fetched = await read_public_body(client, url)
        if not fetched.ok:
            reasons.append(fetched.failure_reason)
            continue
        sections = extract_html_sections(fetched.body)
        if sections:
            return sections, fetched.final_url, reasons
    return [], None, reasons


def _initial_metadata(parsed: ParsedPaperId) -> _PaperMetadata:
    return _PaperMetadata(
        doi=parsed.doi,
        pmid=parsed.pmid,
        pmcid=parsed.pmcid,
        canonical_url=parsed.url,
    )


@dataclass(frozen=True, slots=True)
class _ReadQuery:
    """Normalized parameters for one read_paper invocation."""

    identifier: str
    parsed: ParsedPaperId
    requested: list[str] | None
    query: str | None
    max_chars: int


def _build_read_output(
    read_query: _ReadQuery,
    meta: _PaperMetadata,
    *,
    status: PaperAccessStatus,
    source: str,
    all_sections: list[PaperSectionOut],
) -> ReadPaperOut:
    selected, truncated = select_paper_sections(
        all_sections,
        requested=read_query.requested if status == "full_text" else None,
        query=read_query.query if status == "full_text" else None,
        max_chars=read_query.max_chars,
    )
    available = [s.heading for s in all_sections]
    requested_empty = (
        bool(read_query.requested) and status == "full_text" and not selected
    )
    url = _canonical_url(meta, read_query.parsed)
    return ReadPaperOut(
        identifier=read_query.identifier,
        status=status,
        source=source,
        title=meta.title,
        year=meta.year,
        journal=meta.journal,
        authors=meta.authors[:8],
        doi=meta.doi,
        pmid=meta.pmid,
        pmcid=meta.pmcid,
        url=url,
        available_sections=available,
        sections=selected,
        truncated=truncated,
        sources=_make_sources(meta, url, status=status),
        guidance=_guidance_for_status(
            status=status,
            truncated=truncated,
            requested_empty=requested_empty,
            available_sections=available,
        ),
    )


def _merge_abstract(
    sections: list[PaperSectionOut], abstract: str | None
) -> list[PaperSectionOut]:
    if not abstract:
        return sections
    has_abs = any(
        s.sec_type == "abstract" or "abstract" in s.heading.casefold() for s in sections
    )
    if has_abs:
        return sections
    return [
        PaperSectionOut(heading="Abstract", sec_type="abstract", text=abstract),
        *sections,
    ]


class FullTextPaperService:
    """Resolve and extract open-access paper sections from Europe PMC and OA URLs."""

    def __init__(self, *, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS) -> None:
        self._timeout = timeout_seconds

    async def read(
        self,
        identifier: str,
        *,
        sections: list[str] | None = None,
        query: str | None = None,
        max_chars: int = _DEFAULT_MAX_CHARS,
    ) -> ReadPaperOut:
        parsed = parse_paper_identifier(identifier)
        read_query = _ReadQuery(
            identifier=identifier,
            parsed=parsed,
            requested=sections,
            query=query,
            max_chars=max_chars,
        )
        meta = _initial_metadata(parsed)
        async with httpx.AsyncClient(
            timeout=self._timeout, headers={"User-Agent": API_USER_AGENT}
        ) as client:
            await _lookup_epmc_metadata(client, parsed, meta)
            await _lookup_openalex_oa(client, meta)
            await _lookup_pubmed_metadata(client, meta)
            _add_unique_url(meta.oa_html_urls, parsed.url)
            return await self._resolve_sections(client, read_query, meta)

    async def _resolve_sections(
        self,
        client: httpx.AsyncClient,
        read_query: _ReadQuery,
        meta: _PaperMetadata,
    ) -> ReadPaperOut:
        xml_sections = await _fetch_epmc_xml_sections(client, meta.pmcid)
        if xml_sections:
            return _build_read_output(
                read_query,
                meta,
                status="full_text",
                source="europepmc_xml",
                all_sections=_merge_abstract(xml_sections, meta.abstract),
            )
        ncbi_sections = await _fetch_ncbi_pmc_xml_sections(client, meta.pmcid)
        if ncbi_sections:
            return _build_read_output(
                read_query,
                meta,
                status="full_text",
                source="ncbi_pmc_xml",
                all_sections=_merge_abstract(ncbi_sections, meta.abstract),
            )
        html_sections, fetched_url, reasons = await _fetch_oa_html_sections(
            client, meta.oa_html_urls
        )
        if html_sections:
            if fetched_url and not meta.canonical_url:
                meta.canonical_url = fetched_url
            return _build_read_output(
                read_query,
                meta,
                status="full_text",
                source="oa_html",
                all_sections=_merge_abstract(html_sections, meta.abstract),
            )
        status = _classify_unavailable(meta, reasons)
        fallback = (
            [
                PaperSectionOut(
                    heading="Abstract", sec_type="abstract", text=meta.abstract
                )
            ]
            if meta.abstract
            else []
        )
        return _build_read_output(
            read_query,
            meta,
            status=status,
            source=meta.metadata_source if meta.abstract else "",
            all_sections=fallback,
        )
