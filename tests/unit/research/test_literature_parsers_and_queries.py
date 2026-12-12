"""Literature client camelCase payloads and strict-AND query resilience."""

from __future__ import annotations

from types import TracebackType
from typing import ClassVar

import pytest
from pydantic import JsonValue

from veupathdb_mcp.research import tools
from veupathdb_mcp.research.literature.clients import europepmc
from veupathdb_mcp.research.literature.clients._base import SearchResponse
from veupathdb_mcp.research.literature.clients.europepmc import EuropePmcClient
from veupathdb_mcp.research.literature.papers import (
    EuropePmcRawResult,
    OpenAlexRawWork,
    SemanticScholarRawPaper,
)
from veupathdb_mcp.research.literature.processing import LiteratureSearchResponse
from veupathdb_mcp.research.literature.search import LiteratureSearchService
from veupathdb_mcp.research.models import SourceStatus
from veupathdb_mcp.research.text import dedupe_query_terms, relax_strict_query


class _EpmcStubResponse:
    def __init__(self, payload: JsonValue) -> None:
        self._payload = payload
        self.text = ""

    def raise_for_status(self) -> None:
        return

    def json(self) -> JsonValue:
        return self._payload


class _EpmcStubClient:
    payload: ClassVar[JsonValue] = {}

    def __init__(self, *, timeout: float, headers: dict[str, str]) -> None:
        del timeout, headers

    async def __aenter__(self) -> _EpmcStubClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        return False

    async def get(
        self,
        url: str,
        params: dict[str, str],
        *,
        follow_redirects: bool = False,
    ) -> _EpmcStubResponse:
        del url, params, follow_redirects
        return _EpmcStubResponse(self.payload)


async def test_europepmc_parses_real_camelcase_result_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _EpmcStubClient.payload = {
        "hitCount": 2,
        "resultList": {
            "result": [
                {
                    "title": "Structure of malaria CyRPA",
                    "pubYear": "2022",
                    "doi": "10.1234/cyrpa",
                    "pmid": "12345678",
                    "authorString": "Favuzza P, Guffart E",
                    "journalTitle": "eLife",
                    "abstractText": "CyRPA is essential for invasion.",
                },
                {
                    "title": "Range year entry",
                    "pubYear": "2020-2021",
                    "doi": "10.1234/range",
                    "authorString": "Doe J",
                    "journalTitle": "Malaria Journal",
                    "abstractText": "Abstract text.",
                },
            ]
        },
    }
    monkeypatch.setattr(europepmc.httpx, "AsyncClient", _EpmcStubClient)

    response = await EuropePmcClient().search(
        "Plasmodium falciparum CyRPA", limit=5, abstract_max_chars=500
    )

    assert len(response.results) == 2
    first, second = response.results
    assert first.year == 2022
    assert first.authors == ["Favuzza P", "Guffart E"]
    assert first.journal_title == "eLife"
    assert first.abstract == "CyRPA is essential for invasion."
    assert second.year is None
    assert EuropePmcRawResult.model_validate({"pubYear": "2024"}).pub_year == 2024


def test_semantic_scholar_and_openalex_parse_current_wire_keys() -> None:
    s2 = SemanticScholarRawPaper.model_validate(
        {
            "title": "CyRPA paper",
            "year": 2022,
            "externalIds": {"DOI": "10.1000/s2", "PubMed": "99999"},
        }
    ).to_parsed_paper()
    assert s2.doi == "10.1000/s2"
    assert s2.pmid == "99999"

    oa = OpenAlexRawWork.model_validate(
        {
            "title": "OpenAlex paper",
            "publication_year": 2023,
            "host_venue": None,
            "primary_location": {"source": {"display_name": "Nature"}},
        }
    ).to_parsed_paper()
    assert oa.journal_title == "Nature"


def test_dedupe_and_relax_strict_query() -> None:
    assert (
        dedupe_query_terms(
            "Plasmodium falciparum MSP5 vaccine candidate LSA3 Vaccine candidate"
        )
        == "Plasmodium falciparum MSP5 vaccine candidate LSA3"
    )
    assert (
        dedupe_query_terms('("CyRPA" OR "MSP5") AND vaccine vaccine')
        == '("CyRPA" OR "MSP5") AND vaccine vaccine'
    )
    assert (
        relax_strict_query("Plasmodium falciparum CyRPA vaccine candidate review study")
        == "Plasmodium falciparum CyRPA vaccine"
    )
    assert relax_strict_query("Plasmodium falciparum CyRPA") is None


async def test_literature_service_relaxes_strict_query_on_zero_hits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_epmc: list[str] = []

    async def _epmc(
        _self: EuropePmcClient,
        query: str,
        *,
        limit: int,
        abstract_max_chars: int,
    ) -> SearchResponse:
        del limit, abstract_max_chars
        seen_epmc.append(query)
        if "review" in query:
            return SearchResponse(
                query=query, source="europepmc", results=[], citations=[]
            )
        paper = EuropePmcRawResult(
            title="Found after relaxation", doi="10.1/ok"
        ).to_parsed_paper()
        return SearchResponse(
            query=query, source="europepmc", results=[paper], citations=[]
        )

    monkeypatch.setattr(EuropePmcClient, "search", _epmc)

    response = await LiteratureSearchService().search(
        "Plasmodium falciparum CyRPA vaccine candidate review review",
        source="europepmc",
        limit=5,
    )

    assert seen_epmc == [
        "Plasmodium falciparum CyRPA vaccine candidate review",
        "Plasmodium falciparum CyRPA vaccine",
    ]
    assert [r.title for r in response.results] == ["Found after relaxation"]


async def test_single_source_zero_hits_still_gives_strict_and_guidance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _empty(
        _self: LiteratureSearchService, query: str, **kwargs: object
    ) -> LiteratureSearchResponse:
        del query, kwargs
        return LiteratureSearchResponse(
            query="Plasmodium falciparum MSP5 LSA3",
            source="pubmed",
            sort="relevance",
            include_abstract=True,
            abstract_max_chars=2000,
            max_authors=5,
            filters=tools.DEFAULT_FILTERS,
            results=[],
            citations=[],
            sources_status=[SourceStatus(source="pubmed", results=0)],
        )

    monkeypatch.setattr(LiteratureSearchService, "search", _empty)

    out = await tools.literature_search(
        "Plasmodium falciparum MSP5 LSA3", source="pubmed"
    )

    assert "Europe PMC and PubMed returned nothing" in out.guidance
    assert "shorter query" in out.guidance
    assert "OR" in out.guidance
