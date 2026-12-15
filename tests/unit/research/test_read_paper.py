"""Unit tests for open-access full-text resolution and section extraction."""

from __future__ import annotations

import httpx
import pytest
import respx

from veupathdb_mcp.research import text
from veupathdb_mcp.research.literature.full_text import parse_paper_identifier
from veupathdb_mcp.research.tools import read_paper

_EPMC_SEARCH = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
_EPMC_XML = "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC9990001/fullTextXML"
_OPENALEX_DOI = "https://api.openalex.org/works/https://doi.org/"
_OPENALEX_PMID = "https://api.openalex.org/works/pmid:"
_NCBI_EFETCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"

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


_JATS_BACK_AND_TABLES_XML = (
    """<?xml version="1.0" encoding="UTF-8"?>
<article xmlns:xlink="http://www.w3.org/1999/xlink">
  <front>
    <article-meta>
      <abstract><p>Clinical isolate gametocyte study abstract.</p></abstract>
      <custom-meta-group>
        <custom-meta id="pmc-prop-open-access"><meta-name>pmc-prop-open-access</meta-name><meta-value>yes</meta-value></custom-meta>
        <custom-meta id="data-availability"><meta-name>Data Availability</meta-name><meta-value>PLOS meta accession GSE123456.</meta-value></custom-meta>
      </custom-meta-group>
      <notes notes-type="data-availability"><p>Code repository at https://github.com/example/gametocyte.</p></notes>
      <notes notes-type="COI-statement"><p>No conflict declared here.</p></notes>
    </article-meta>
  </front>
  <body>
    <sec sec-type="ack">
      <title>Acknowledgements</title>
      <p>Should not appear in body sections.</p>
    </sec>
    <sec sec-type="associated-data">
      <title>Associated Data</title>
      <p>Associated BioSample SAMN999999.</p>
    </sec>
    <sec sec-type="results">
      <title>Results</title>
      <p>Initial clinical isolate QC paragraph.</p>
      <p>"""
    + ("Long filler paragraph describing sequencing depth and mapping metrics. " * 260)
    + """</p>
      <p>Crucial late discovery mentioning BioProject PRJNA736296 and PF3D7_0608100 expression.</p>
      <table-wrap id="t1">
        <label>TABLE 1</label>
        <caption><p>Summary counts</p></caption>
        <table>
          <thead><tr><th>Metric</th><th>Value</th></tr></thead>
          <tbody><tr><td>Isolates</td><td>12</td></tr></tbody>
        </table>
      </table-wrap>
      <table-wrap id="t3">
        <label>TABLE 3</label>
        <caption><p>Shared gametocyte genes</p></caption>
        <table>
          <thead><tr><th>GeneID</th><th>Product</th></tr></thead>
          <tbody>
"""
    + "".join(
        f"            <tr><td>PF3D7_{i:07d}</td><td>Gene {i}<xref>\n<sup>\na\n</sup>\n</xref></td></tr>\n"
        for i in range(1, 54)
    )
    + """          </tbody>
        </table>
      </table-wrap>
      <table-wrap id="t4">
        <label>TABLE 4</label>
        <caption><p>Large supplementary table</p></caption>
        <table>
          <thead><tr><th>GeneID</th><th>Score</th></tr></thead>
          <tbody>
"""
    + "".join(
        f"            <tr><td>PF3D7_9{i:06d}</td><td>{i}</td></tr>\n"
        for i in range(1, 210)
    )
    + """          </tbody>
        </table>
      </table-wrap>
    </sec>
  </body>
  <back>
    <ack><title>ACKNOWLEDGMENTS</title><p>We thank the clinic staff.</p></ack>
    <sec sec-type="data-availability">
      <title>DATA AVAILABILITY</title>
      <p>Raw RNA-seq reads are in NCBI SRA under BioProject <ext-link xlink:href="https://www.ncbi.nlm.nih.gov/sra/PRJNA736296">PRJNA736296</ext-link>.</p>
    </sec>
    <sec sec-type="ethics">
      <title>ETHICS APPROVAL</title>
      <p>IRB approval number 12345.</p>
    </sec>
    <sec sec-type="supplementary-material">
      <title>SUPPLEMENTAL MATERIAL</title>
      <p>Table S3 gene list in Supplemental File 1.</p>
    </sec>
    <notes notes-type="data-availability">
      <title>Data Availability Statement</title>
      <p>Secondary validation reads in ENA PRJEB55555.</p>
    </notes>
    <ref-list>
      <title>REFERENCES</title>
      <ref><mixed-citation>Citation text excluded.</mixed-citation></ref>
    </ref-list>
  </back>
</article>
"""
)


@respx.mock
async def test_read_paper_extracts_jats_back_data_availability_and_supplementary() -> (
    None
):
    respx.get(_EPMC_SEARCH).respond(json={"resultList": {"result": []}})
    respx.get(_EPMC_XML).respond(text=_JATS_BACK_AND_TABLES_XML)

    full = await read_paper("PMC9990001")
    assert "DATA AVAILABILITY" in full.available_sections
    assert "SUPPLEMENTAL MATERIAL" in full.available_sections
    assert "Data Availability Statement" in full.available_sections
    assert "Data Availability" in full.available_sections
    assert "Associated Data" in full.available_sections
    assert "ACKNOWLEDGMENTS" not in full.available_sections
    assert "Acknowledgements" not in full.available_sections
    assert "ETHICS APPROVAL" not in full.available_sections
    assert "REFERENCES" not in full.available_sections
    assert "Tables" not in full.available_sections

    da = await read_paper("PMC9990001", sections=["data_availability"])
    assert da.status == "full_text"
    combined_da = "\n".join(s.text for s in da.sections)
    assert "PRJNA736296" in combined_da
    assert "PRJEB55555" in combined_da
    assert "GSE123456" in combined_da
    assert "SAMN999999" in combined_da
    assert "github.com/example/gametocyte" in combined_da
    assert "No conflict declared" not in combined_da
    assert "We thank the clinic" not in combined_da
    assert "Should not appear" not in combined_da
    assert "pmc-prop-open-access" not in combined_da

    sup = await read_paper("PMC9990001", sections=["supplementary"])
    assert sup.status == "full_text"
    assert "Table S3 gene list" in "\n".join(s.text for s in sup.sections)


@respx.mock
async def test_read_paper_preserves_all_table3_rows_marks_truncation_and_filters_table() -> (
    None
):
    respx.get(_EPMC_SEARCH).respond(json={"resultList": {"result": []}})
    respx.get(_EPMC_XML).respond(text=_JATS_BACK_AND_TABLES_XML)

    table3 = await read_paper("PMC9990001", sections=["Table 3"], max_chars=24000)
    assert table3.status == "full_text"
    t3_text = "\n".join(s.text for s in table3.sections)
    assert "TABLE 3" in t3_text
    assert "PF3D7_0000001" in t3_text
    assert "PF3D7_0000053" in t3_text
    assert "TABLE 1" not in t3_text
    assert "Summary counts" not in t3_text

    tables = await read_paper("PMC9990001", sections=["tables"], max_chars=24000)
    all_tables_text = "\n".join(s.text for s in tables.sections)
    assert "TABLE 1" in all_tables_text
    assert "TABLE 3" in all_tables_text
    assert "[Table truncated: showing 200 of 210 rows]" in all_tables_text


@respx.mock
async def test_read_paper_query_excerpt_captures_late_matches_in_xml() -> None:
    respx.get(_EPMC_SEARCH).respond(json={"resultList": {"result": []}})
    respx.get(_EPMC_XML).respond(text=_JATS_BACK_AND_TABLES_XML)

    focused = await read_paper(
        "PMC9990001",
        sections=["results"],
        query="PRJNA736296 PF3D7_0608100",
        max_chars=2000,
    )
    assert focused.status == "full_text"
    assert focused.truncated is True
    assert len(focused.sections) == 1
    excerpt = focused.sections[0].text
    assert len(excerpt) <= 2000
    assert "PRJNA736296" in excerpt
    assert "PF3D7_0608100" in excerpt
    assert "[...]" in excerpt


_OA_MULTI_PUBLISHER_HTML = (
    """<!doctype html>
<html>
  <head><title>MDPI and BMC Conventions</title></head>
  <body>
    <article>
      <h1>Multi-Publisher Open Access Article</h1>
      <h2>Results</h2>
      <p>Opening paragraph before long methods/results narrative.</p>
      <p>"""
    + ("Intermediate transcriptomic analysis text across life stages. " * 280)
    + """</p>
      <p>Late validation revealed target PF3D7_1133400 and BioProject PRJNA888888.</p>
      <table>
        <caption>Table 2 - Prioritized targets</caption>
        <tr><th>GeneID</th><th>Stage</th></tr>
        <tr><td>PF3D7_1133400</td><td>Gametocyte</td></tr>
      </table>
      <h2>Data Availability Statement</h2>
      <p>Sequencing data are deposited under ENA accession PRJEB77777.</p>
      <h2>Availability of data and materials</h2>
      <p>Code and matrices are available upon request and via Zenodo 10.5281/zenodo.999.</p>
      <h2>Supporting Information</h2>
      <p>Additional file 1 contains Table S1.</p>
      <h2>Funding</h2>
      <p>Grant F12345 funded this work.</p>
      <h2>Ethics approval</h2>
      <p>Approved by local IRB.</p>
      <h2>Competing Interests</h2>
      <p>The authors declare no competing interests.</p>
      <h2>Acknowledgments</h2>
      <p>Thank you to reviewers.</p>
      <h2>References</h2>
      <p>1. First Author, 2025.</p>
    </article>
  </body>
</html>
"""
)


@respx.mock
async def test_read_paper_html_keeps_data_availability_supporting_info_tables_and_query_excerpts() -> (
    None
):
    doi = "10.3390/biology9990002"
    respx.get(_EPMC_SEARCH).respond(json={"resultList": {"result": []}})
    respx.get(f"{_OPENALEX_DOI}{doi}").respond(
        json={
            "open_access": {
                "is_oa": True,
                "oa_url": "https://oa.example.org/multi-publisher",
            }
        }
    )
    respx.get("https://93.184.215.14/multi-publisher").respond(
        text=_OA_MULTI_PUBLISHER_HTML,
        headers={"content-type": "text/html; charset=utf-8"},
    )

    full = await read_paper(doi, max_chars=24000)
    assert full.status == "full_text"
    assert "Data Availability Statement" in full.available_sections
    assert "Availability of data and materials" in full.available_sections
    assert "Supporting Information" in full.available_sections
    for boilerplate in (
        "Funding",
        "Ethics approval",
        "Competing Interests",
        "Acknowledgments",
        "References",
    ):
        assert boilerplate not in full.available_sections

    tables = await read_paper(doi, sections=["tables"])
    assert "Table: Table 2 - Prioritized targets" in "\n".join(
        s.text for s in tables.sections
    )

    focused = await read_paper(
        doi,
        sections=["results"],
        query="PRJNA888888 PF3D7_1133400",
        max_chars=2000,
    )
    assert focused.status == "full_text"
    excerpt = focused.sections[0].text
    assert len(excerpt) <= 2000
    assert "PF3D7_1133400" in excerpt
    assert "PRJNA888888" in excerpt
    assert "[...]" in excerpt


@respx.mock
async def test_read_paper_falls_back_to_openalex_pmid_and_ncbi_pmc_xml_when_epmc_times_out() -> (
    None
):
    pmid = "35744609"
    respx.get(_EPMC_SEARCH).mock(side_effect=httpx.ReadTimeout("EPMC timed out"))
    respx.get(f"{_OPENALEX_PMID}{pmid}").respond(
        json={
            "title": "Pre-Erythrocytic Antigen Genetic Analysis",
            "publication_year": 2022,
            "doi": "https://doi.org/10.3390/microorganisms10061090",
            "ids": {
                "pmcid": "https://www.ncbi.nlm.nih.gov/pmc/articles/9231253",
            },
            "open_access": {"is_oa": True, "oa_url": None},
        }
    )
    respx.get(
        "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC9231253/fullTextXML"
    ).mock(side_effect=httpx.ReadTimeout("EPMC XML timed out"))
    respx.get(
        _NCBI_EFETCH, params={"db": "pmc", "id": "PMC9231253", "retmode": "xml"}
    ).respond(text=_JATS_XML)

    result = await read_paper(pmid, sections=["methods"])

    assert result.status == "full_text"
    assert result.source == "ncbi_pmc_xml"
    assert result.pmcid == "PMC9231253"
    assert result.doi == "10.3390/microorganisms10061090"
    assert result.title == "Pre-Erythrocytic Antigen Genetic Analysis"
    assert [sec.heading for sec in result.sections] == ["Materials and Methods"]
    assert "SignalP score above 0.7" in result.sections[0].text
    assert len(result.sources) == 1
    assert result.sources[0].title == result.title


@respx.mock
async def test_read_paper_falls_back_to_pubmed_efetch_abstract_when_epmc_and_openalex_miss() -> (
    None
):
    pmid = "24827907"
    pubmed_xml = """<?xml version="1.0" encoding="UTF-8"?>
<PubmedArticleSet>
  <PubmedArticle>
    <MedlineCitation>
      <PMID>24827907</PMID>
      <Article>
        <Journal>
          <JournalIssue><PubDate><Year>2014</Year></PubDate></JournalIssue>
          <Title>Molecular Therapy</Title>
        </Journal>
        <ArticleTitle>A next-generation genetically attenuated parasite created by triple gene deletion.</ArticleTitle>
        <Abstract>
          <AbstractText Label="BACKGROUND">P52 and P36 are critical for liver stage development.</AbstractText>
          <AbstractText Label="RESULTS">Triple knockout arrested in liver stage.</AbstractText>
        </Abstract>
        <AuthorList>
          <Author><LastName>Mikolajczak</LastName><ForeName>Sebastian A</ForeName></Author>
        </AuthorList>
      </Article>
    </MedlineCitation>
    <PubmedData>
      <ArticleIdList>
        <ArticleId IdType="doi">10.1038/mt.2014.85</ArticleId>
        <ArticleId IdType="pmc">PMC4435496</ArticleId>
      </ArticleIdList>
    </PubmedData>
  </PubmedArticle>
</PubmedArticleSet>"""
    respx.get(_EPMC_SEARCH).mock(side_effect=httpx.ReadTimeout("EPMC timed out"))
    respx.get(f"{_OPENALEX_PMID}{pmid}").respond(status_code=404)
    respx.get(
        _NCBI_EFETCH, params={"db": "pubmed", "id": pmid, "retmode": "xml"}
    ).respond(text=pubmed_xml)
    respx.get(
        "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC4435496/fullTextXML"
    ).respond(status_code=404)
    respx.get(
        _NCBI_EFETCH, params={"db": "pmc", "id": "PMC4435496", "retmode": "xml"}
    ).respond(status_code=404)

    result = await read_paper(pmid)

    assert result.status == "abstract_only"
    assert result.source == "pubmed_metadata"
    assert result.title == (
        "A next-generation genetically attenuated parasite created by triple gene deletion."
    )
    assert result.doi == "10.1038/mt.2014.85"
    assert result.pmcid == "PMC4435496"
    assert result.year == 2014
    assert result.journal == "Molecular Therapy"
    assert len(result.sections) == 1
    assert (
        "BACKGROUND: P52 and P36 are critical for liver stage development."
        in result.sections[0].text
    )
    assert (
        "RESULTS: Triple knockout arrested in liver stage." in result.sections[0].text
    )
    assert len(result.sources) == 1
    assert result.sources[0].title == result.title


@respx.mock
async def test_read_paper_not_found_emits_no_bare_url_source() -> None:
    respx.get(_EPMC_SEARCH).respond(json={"resultList": {"result": []}})
    respx.get(f"{_OPENALEX_PMID}99999999").respond(status_code=404)
    respx.get(
        _NCBI_EFETCH, params={"db": "pubmed", "id": "99999999", "retmode": "xml"}
    ).respond(text="<PubmedArticleSet></PubmedArticleSet>")

    pmid_result = await read_paper("99999999")
    assert pmid_result.status == "not_found"
    assert pmid_result.sources == []

    doi = "10.9999/unknown-paper"
    respx.get(f"{_OPENALEX_DOI}{doi}").respond(status_code=404)
    doi_result = await read_paper(doi)
    assert doi_result.status == "not_found"
    assert doi_result.sources == []
