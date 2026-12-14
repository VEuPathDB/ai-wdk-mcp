"""Unit tests for open-access full-text resolution and section extraction."""

from __future__ import annotations

import pytest
import respx

from veupathdb_mcp.research import text
from veupathdb_mcp.research.literature.full_text import parse_paper_identifier
from veupathdb_mcp.research.tools import read_paper

_EPMC_SEARCH = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
_EPMC_XML = "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC9990001/fullTextXML"
_OPENALEX_DOI = "https://api.openalex.org/works/https://doi.org/"

_JATS_XML = (
    """<?xml version="1.0" encoding="UTF-8"?>
<article>
  <front>
    <article-meta>
      <abstract>
        <p>Abstract summary for candidate prioritization.</p>
      </abstract>
    </article-meta>
  </front>
  <body>
    <sec sec-type="intro">
      <title>Introduction</title>
      <p>Background text about malaria vaccine targets.</p>
    </sec>
    <sec sec-type="methods">
      <title>Materials and Methods</title>
      <p>Genes with SignalP score above 0.7 and transmembrane domains between 1 and 3 were kept.</p>
      <table-wrap>
        <label>Table 1</label>
        <caption><p>Filter cutoffs</p></caption>
        <table>
          <thead><tr><th>Stage</th><th>Cutoff</th></tr></thead>
          <tbody>
            <tr><td>SignalP</td><td>&gt;= 0.7</td></tr>
            <tr><td>VaxiJen</td><td>&gt;= 0.5</td></tr>
          </tbody>
        </table>
      </table-wrap>
    </sec>
    <sec sec-type="results">
      <title>Results</title>
      <p>Top candidate PF3D7_0608100 passed every screen.</p>
      <p>"""
    + ("Filler sentence for truncation checks. " * 40)
    + """</p>
    </sec>
    <ref-list>
      <title>References</title>
      <ref><mixed-citation>Should never appear in extracted text.</mixed-citation></ref>
    </ref-list>
  </body>
</article>
"""
)

_OA_HTML = """<!doctype html>
<html>
  <head><title>Open Access Study</title></head>
  <body>
    <nav>Toggle navigation Menu Home</nav>
    <h1>Integrated Omics Vaccine Screen</h1>
    <h2>Methods</h2>
    <p>Signal peptide prediction used SignalP-6.0 with a probability threshold of 0.75 across all Plasmodium falciparum 3D7 predicted proteins downloaded from PlasmoDB.</p>
    <p>Essentiality filtering kept genes with mutagenesis index score below 0.3 in PlasmoDB and required expression percentile above 75 in intraerythrocytic blood stages.</p>
    <p>Antigenicity, allergenicity, and toxicity screens were applied sequentially to prioritize conserved surface-exposed multi-epitope vaccine candidates across field isolates.</p>
    <table>
      <tr><th>Filter</th><th>Threshold</th></tr>
      <tr><td>Allergenicity</td><td>AllerTOP non-allergen</td></tr>
      <tr><td>Antigenicity</td><td>VaxiJen >= 0.5</td></tr>
    </table>
    <h2>Results</h2>
    <p>Twelve prioritized antigens survived conservation, transcriptomics expression, essentiality, and epitope checks across reference and clinical strains.</p>
    <h2>References</h2>
    <p>1. Author et al. Journal 2024.</p>
    <script>console.log("ignore script");</script>
  </body>
</html>
"""


@pytest.fixture(autouse=True)
def _public_test_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    addresses = {
        "oa.example.org": ["93.184.215.14"],
        "publisher.example.org": ["93.184.215.15"],
        "paywall.example.org": ["93.184.215.16"],
    }

    async def _resolve(host: str, port: int) -> list[str]:
        del port
        return addresses[host]

    monkeypatch.setattr(text, "_addresses", _resolve)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("PMC5809496", ("PMC5809496", None, None, None)),
        ("pmcid:pmc5809496", ("PMC5809496", None, None, None)),
        ("10.3390/biology15232285", (None, None, "10.3390/biology15232285", None)),
        (
            "https://doi.org/10.3390/biology15232285",
            (
                None,
                None,
                "10.3390/biology15232285",
                "https://doi.org/10.3390/biology15232285",
            ),
        ),
        ("PMID:29473024", (None, "29473024", None, None)),
        (
            "https://europepmc.org/articles/PMC5809496",
            ("PMC5809496", None, None, "https://europepmc.org/articles/PMC5809496"),
        ),
    ],
)
def test_parse_paper_identifier(
    raw: str, expected: tuple[str | None, str | None, str | None, str | None]
) -> None:
    parsed = parse_paper_identifier(raw)
    assert (parsed.pmcid, parsed.pmid, parsed.doi, parsed.url) == expected


@respx.mock
async def test_read_paper_extracts_europepmc_jats_sections_and_tables() -> None:
    doi = "10.1371/journal.ppat.9990001"
    respx.get(_EPMC_SEARCH).respond(
        json={
            "resultList": {
                "result": [
                    {
                        "title": "Vaccine screen in <i>P. falciparum</i>",
                        "pubYear": "2026",
                        "doi": doi,
                        "pmid": "40000001",
                        "pmcid": "PMC9990001",
                        "authorString": "Mamudu A, Mensah K",
                        "journalTitle": "Biology",
                        "isOpenAccess": "Y",
                        "abstractText": "Abstract summary for candidate prioritization.",
                    }
                ]
            }
        }
    )
    respx.get(f"{_OPENALEX_DOI}{doi}").respond(json={})
    respx.get(_EPMC_XML).respond(text=_JATS_XML)

    result = await read_paper(doi, sections=["methods"])

    assert result.status == "full_text"
    assert result.source == "europepmc_xml"
    assert result.pmcid == "PMC9990001"
    assert result.available_sections == [
        "Abstract",
        "Introduction",
        "Materials and Methods",
        "Results",
    ]
    assert [sec.heading for sec in result.sections] == ["Materials and Methods"]
    methods_text = result.sections[0].text
    assert "SignalP score above 0.7" in methods_text
    assert "| Stage | Cutoff |" in methods_text
    assert "| VaxiJen | >= 0.5 |" in methods_text
    assert "Should never appear" not in methods_text
    assert len(result.sources) == 1
    assert "PMC9990001" in result.sources[0].url


@respx.mock
async def test_read_paper_respects_max_chars_and_query_ranking() -> None:
    respx.get(_EPMC_SEARCH).respond(json={"resultList": {"result": []}})
    respx.get(_EPMC_XML).respond(text=_JATS_XML)

    focused = await read_paper("PMC9990001", query="VaxiJen SignalP", max_chars=1000)

    assert focused.status == "full_text"
    assert focused.truncated is True
    assert focused.sections[0].heading == "Materials and Methods"
    assert sum(len(s.text) for s in focused.sections) <= 1000
    assert "Introduction" in focused.guidance


@respx.mock
async def test_read_paper_falls_back_to_oa_html_when_not_in_epmc_xml() -> None:
    doi = "10.3390/biology15232285"
    respx.get(_EPMC_SEARCH).respond(
        json={
            "resultList": {
                "result": [
                    {
                        "title": "Integrated Omics Vaccine Design",
                        "pubYear": 2026,
                        "doi": doi,
                        "isOpenAccess": "Y",
                        "abstractText": "Short abstract.",
                        "fullTextUrlList": {
                            "fullTextUrl": [
                                {
                                    "availabilityCode": "OA",
                                    "documentStyle": "html",
                                    "site": "Publisher",
                                    "url": "https://oa.example.org/article",
                                }
                            ]
                        },
                    }
                ]
            }
        }
    )
    respx.get(f"{_OPENALEX_DOI}{doi}").respond(json={})
    respx.get("https://93.184.215.14/article").respond(
        text=_OA_HTML,
        headers={"content-type": "text/html; charset=utf-8"},
    )

    result = await read_paper(doi)

    assert result.status == "full_text"
    assert result.source == "oa_html"
    headings = [s.heading for s in result.sections]
    assert "Methods" in headings
    assert "Results" in headings
    assert "References" not in headings
    methods = next(s for s in result.sections if s.heading == "Methods")
    assert "| Antigenicity | VaxiJen >= 0.5 |" in methods.text
    assert "Toggle navigation" not in methods.text
    assert "ignore script" not in methods.text


@respx.mock
async def test_read_paper_reports_publisher_blocked_honestly() -> None:
    doi = "10.3390/biology15232285"
    respx.get(_EPMC_SEARCH).respond(
        json={
            "resultList": {
                "result": [
                    {
                        "title": "Blocked OA Article",
                        "doi": doi,
                        "isOpenAccess": "Y",
                        "abstractText": "Abstract kept on block.",
                        "fullTextUrlList": {
                            "fullTextUrl": [
                                {
                                    "availabilityCode": "OA",
                                    "documentStyle": "html",
                                    "site": "MDPI",
                                    "url": "https://publisher.example.org/blocked",
                                }
                            ]
                        },
                    }
                ]
            }
        }
    )
    respx.get(f"{_OPENALEX_DOI}{doi}").respond(json={})
    respx.get("https://93.184.215.15/blocked").respond(
        status_code=403,
        text="Just a moment... Enable JavaScript and cookies",
    )

    result = await read_paper(doi)

    assert result.status == "publisher_blocked"
    assert len(result.sections) == 1
    assert "Abstract kept on block." in result.sections[0].text
    assert "blocked" in result.guidance.lower()


@respx.mock
async def test_read_paper_reports_paywalled_with_abstract() -> None:
    doi = "10.1016/j.cell.2026.01.001"
    respx.get(_EPMC_SEARCH).respond(
        json={
            "resultList": {
                "result": [
                    {
                        "title": "Subscription Article",
                        "doi": doi,
                        "isOpenAccess": "N",
                        "abstractText": "Paywalled paper abstract.",
                    }
                ]
            }
        }
    )
    respx.get(f"{_OPENALEX_DOI}{doi}").respond(
        json={"open_access": {"is_oa": False, "oa_url": None}}
    )

    result = await read_paper(doi)

    assert result.status == "paywalled"
    assert len(result.sections) == 1
    assert result.sections[0].text == "Paywalled paper abstract."
    assert "subscription wall" in result.guidance.lower()


@pytest.mark.parametrize(
    "internal_url",
    [
        "http://127.0.0.1:8000/internal",
        "http://169.254.169.254/latest/meta-data/",
    ],
)
async def test_read_paper_refuses_non_public_urls(internal_url: str) -> None:
    with respx.mock(assert_all_called=False) as router:
        result = await read_paper(internal_url)
        assert result.status == "not_found"
        assert router.calls.call_count == 0


@respx.mock
async def test_read_paper_returns_not_found_for_unknown_doi() -> None:
    doi = "10.9999/missing-paper"
    respx.get(_EPMC_SEARCH).respond(json={"resultList": {"result": []}})
    respx.get(f"{_OPENALEX_DOI}{doi}").respond(status_code=404)

    result = await read_paper(doi)

    assert result.status == "not_found"
    assert result.sections == []
