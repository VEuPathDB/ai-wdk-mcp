"""A site's dataset records, read from the recorded AllDatasets report, as cards."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests._support.recorded_catalog import LISTS_DATASETS
from tests._support.recordings import TEST_ROOT
from veupathdb import JSONObject
from veupathdb.devtools import WDKExchange
from veupathdb.testing import NEEDS_QA_RECORDING, needs_qa_recording
from veupathdb.wdk import WDKRecordType

from veupathdb_mcp.catalog.catalog_metadata import (
    DATASET_REPORT_PATH,
    dataset_report_request,
    load_dataset_metadata,
)
from veupathdb_mcp.catalog.experiment_card import ExperimentCard

_RECORDED = Path(__file__).parent / "fixtures" / "plasmodb_all_datasets.json"

_KNOWLESI = "Cytoadherent and wild-type P. knowlesi (experiment 2)"
_KNOWLESI_RNASEQ = (
    "GenesByRNASeqpknoH_pknoH_Chuang_Cytoadherant_RNASeq_unstranded_ebi_rnaSeq_RSRC"
)


_ORTHOMCL_TYPES = [
    WDKRecordType(url_segment=name) for name in ("group", "sequence", "helper")
]


class _RecordedSite:
    """A client that answers the report with the recorded body."""

    def __init__(self) -> None:
        self.exchange = WDKExchange.model_validate_json(_RECORDED.read_text())
        self.posted: list[tuple[str, JSONObject]] = []

    async def post(self, path: str, *, json: JSONObject) -> JSONObject:
        self.posted.append((path, json))
        assert self.exchange.response_json is not None
        return self.exchange.response_json


@pytest.fixture(scope="module")
async def plasmodb() -> list[ExperimentCard]:
    return await load_dataset_metadata(_RecordedSite(), "plasmodb", LISTS_DATASETS)


def _named(cards: list[ExperimentCard], name: str) -> ExperimentCard:
    return next(card for card in cards if card.name == name)


@pytest.mark.skipif(
    needs_qa_recording(TEST_ROOT / "unit/catalog/fixtures/plasmodb_all_datasets.json"),
    reason=NEEDS_QA_RECORDING,
)
def test_the_recording_is_the_request_the_build_posts() -> None:
    recorded = WDKExchange.model_validate_json(_RECORDED.read_text())

    assert recorded.url.endswith(f"/plasmo.qa/service{DATASET_REPORT_PATH}")
    assert recorded.request_json == dataset_report_request()


@pytest.mark.skipif(
    needs_qa_recording(TEST_ROOT / "unit/catalog/fixtures/plasmodb_all_datasets.json"),
    reason=NEEDS_QA_RECORDING,
)
async def test_the_build_asks_for_the_attributes_and_tables_a_card_reads() -> None:
    site = _RecordedSite()

    await load_dataset_metadata(site, "plasmodb", LISTS_DATASETS)

    assert site.posted == [(DATASET_REPORT_PATH, dataset_report_request())]
    report = dataset_report_request()["reportConfig"]
    assert report == {
        "attributes": [
            "primary_key",
            "display_name",
            "type",
            "newcategory",
            "organism_prefix",
            "short_attribution",
            "summary",
        ],
        "tables": ["References", "Publications"],
    }


@pytest.mark.skipif(
    needs_qa_recording(TEST_ROOT / "unit/catalog/fixtures/plasmodb_all_datasets.json"),
    reason=NEEDS_QA_RECORDING,
)
def test_the_report_has_one_card_per_dataset(plasmodb: list[ExperimentCard]) -> None:
    assert len(plasmodb) == 337
    assert len({card.dataset_id for card in plasmodb}) == 337
    assert {card.site_id for card in plasmodb} == {"plasmodb"}


@pytest.mark.skipif(
    needs_qa_recording(TEST_ROOT / "unit/catalog/fixtures/plasmodb_all_datasets.json"),
    reason=NEEDS_QA_RECORDING,
)
def test_a_card_reads_its_dataset_without_markup(
    plasmodb: list[ExperimentCard],
) -> None:
    card = _named(plasmodb, _KNOWLESI)

    assert card.dataset_id == "DS_00f985857c"
    assert card.organism == "Plasmodium knowlesi strain H"
    assert card.assay == "RNASeq"
    assert card.attribution == "Chuang et al. 2022"
    assert card.pmids == ["36056126"]
    assert card.summary == (
        "RNA Seq transcriptome analysis of Plasmodium knowlesi lines with increased "
        "iRBC cytoadhesion activity including 4-, 8-, and 24-hr samples of Pan 0 "
        "and Pan 13."
    )
    assert card.record_url == (
        "https://qa.plasmodb.org/plasmo.qa/app/record/dataset/DS_00f985857c"
    )


@pytest.mark.skipif(
    needs_qa_recording(TEST_ROOT / "unit/catalog/fixtures/plasmodb_all_datasets.json"),
    reason=NEEDS_QA_RECORDING,
)
def test_a_card_names_the_gene_searches_it_feeds_on_its_site(
    plasmodb: list[ExperimentCard],
) -> None:
    card = _named(plasmodb, _KNOWLESI)

    assert card.searches == [
        "GenesByIntronJunctions",
        _KNOWLESI_RNASEQ,
        f"{_KNOWLESI_RNASEQ}DESeq",
        f"{_KNOWLESI_RNASEQ}Percentile",
    ]
    assert "IntronJunctionDynamicSearch" not in card.searches


@pytest.mark.skipif(
    needs_qa_recording(TEST_ROOT / "unit/catalog/fixtures/plasmodb_all_datasets.json"),
    reason=NEEDS_QA_RECORDING,
)
def test_no_card_names_a_search_of_another_record_class(
    plasmodb: list[ExperimentCard],
) -> None:
    named = {search for card in plasmodb for search in card.searches}

    assert [search for search in named if "." in search] == []
    assert "IntronJunctionDynamicSearch" not in named


@pytest.mark.skipif(
    needs_qa_recording(TEST_ROOT / "unit/catalog/fixtures/plasmodb_all_datasets.json"),
    reason=NEEDS_QA_RECORDING,
)
def test_a_dataset_without_a_category_takes_its_type(
    plasmodb: list[ExperimentCard],
) -> None:
    unnamed = sorted(card.name for card in plasmodb if not card.assay)

    assert len([card for card in plasmodb if card.assay == "isolates"]) == 24
    assert len([card for card in plasmodb if card.assay == "feature"]) == 16
    assert unnamed == [
        "Chabbert_TSS",
        "Immune Epitope Database (IEDB)",
        "The Database of Expressed Sequence Tags (dbEST)",
    ]


@pytest.mark.skipif(
    needs_qa_recording(TEST_ROOT / "unit/catalog/fixtures/plasmodb_all_datasets.json"),
    reason=NEEDS_QA_RECORDING,
)
def test_a_dataset_of_several_organisms_lists_them_apart(
    plasmodb: list[ExperimentCard],
) -> None:
    several = [card for card in plasmodb if card.organism.count("; ") == 13]

    assert len(several) == 2
    assert several[0].organism.split("; ")[:2] == [
        "Plasmodium berghei ANKA",
        "Plasmodium chabaudi chabaudi",
    ]


@pytest.mark.skipif(
    needs_qa_recording(TEST_ROOT / "unit/catalog/fixtures/plasmodb_all_datasets.json"),
    reason=NEEDS_QA_RECORDING,
)
def test_a_summary_is_cut_at_six_hundred_characters(
    plasmodb: list[ExperimentCard],
) -> None:
    long = ExperimentCard(
        site_id="plasmodb",
        dataset_id="DS_x",
        name="n",
        organism="o",
        assay="a",
        summary="<p>" + "word " * 200 + "</p>",
        record_url="u",
    )

    assert max(len(card.summary) for card in plasmodb) <= 600
    assert len(long.summary) == 600
    assert "<p>" not in long.summary


@pytest.mark.skipif(
    needs_qa_recording(TEST_ROOT / "unit/catalog/fixtures/plasmodb_all_datasets.json"),
    reason=NEEDS_QA_RECORDING,
)
def test_a_line_names_the_site_organism_assay_and_attribution(
    plasmodb: list[ExperimentCard],
) -> None:
    card = _named(plasmodb, _KNOWLESI)

    assert card.line() == (
        "plasmodb | Plasmodium knowlesi strain H | RNASeq | "
        "Cytoadherent and wild-type P. knowlesi (experiment 2) (Chuang et al. 2022)"
    )


@pytest.mark.skipif(
    needs_qa_recording(TEST_ROOT / "unit/catalog/fixtures/plasmodb_all_datasets.json"),
    reason=NEEDS_QA_RECORDING,
)
def test_every_line_fits_one_hundred_sixty_characters(
    plasmodb: list[ExperimentCard],
) -> None:
    lines = [card.line() for card in plasmodb]

    assert max(len(line) for line in lines) <= 160
    assert all(line.startswith("plasmodb | ") for line in lines)


@pytest.mark.skipif(
    needs_qa_recording(TEST_ROOT / "unit/catalog/fixtures/plasmodb_all_datasets.json"),
    reason=NEEDS_QA_RECORDING,
)
def test_a_line_of_several_organisms_names_the_first_and_counts_the_rest(
    plasmodb: list[ExperimentCard],
) -> None:
    card = next(card for card in plasmodb if card.organism.count("; ") == 13)

    assert card.line().startswith("plasmodb | Plasmodium berghei ANKA and 13 more | ")


@pytest.mark.skipif(
    needs_qa_recording(TEST_ROOT / "unit/catalog/fixtures/plasmodb_all_datasets.json"),
    reason=NEEDS_QA_RECORDING,
)
def test_a_card_survives_its_own_json(plasmodb: list[ExperimentCard]) -> None:
    card = _named(plasmodb, _KNOWLESI)

    assert ExperimentCard.model_validate(card.model_dump(mode="json")) == card
    assert card.model_dump(mode="json", by_alias=True)["datasetId"] == ("DS_00f985857c")


class _OneRecordSite:
    """A client whose report holds the vectorbase record cited by a DOI alone."""

    async def post(self, path: str, *, json: JSONObject) -> JSONObject:
        del path, json
        return {
            "records": [
                {
                    "id": [{"name": "dataset_id", "value": "DS_af57b0e081"}],
                    "attributes": {"display_name": "Head samples"},
                    "tables": {
                        "References": [],
                        "Publications": [
                            {
                                "citation": "DOI linkout",
                                "dataset_id": "DS_af57b0e081",
                                "pmid": None,
                                "url": "https://doi.org/10.1007/978-3-319-24244-6_2",
                            }
                        ],
                    },
                }
            ]
        }


async def test_a_publication_without_a_pmid_keeps_its_dataset() -> None:
    cards = await load_dataset_metadata(_OneRecordSite(), "vectorbase", LISTS_DATASETS)

    assert [card.dataset_id for card in cards] == ["DS_af57b0e081"]
    assert cards[0].pmids == []


async def test_a_site_that_lists_no_dataset_record_type_is_asked_for_none() -> None:
    site = _RecordedSite()

    cards = await load_dataset_metadata(site, "orthomcl", _ORTHOMCL_TYPES)

    assert (cards, site.posted) == ([], [])


@pytest.mark.skipif(
    needs_qa_recording(TEST_ROOT / "unit/catalog/fixtures/plasmodb_all_datasets.json"),
    reason=NEEDS_QA_RECORDING,
)
def test_only_a_measured_dataset_is_ranked_as_an_experiment(
    plasmodb: list[ExperimentCard],
) -> None:
    ranked = {card.assay: card.index_entry().ranked for card in plasmodb}

    assert (
        ranked["Genomes"],
        ranked["Genomes and Annotation"],
        ranked["RNASeq"],
        ranked["Protein targeting and localization"],
    ) == (False, False, True, True)
    assert _named(plasmodb, "Gene ID Mapping File").index_entry().ranked is False
