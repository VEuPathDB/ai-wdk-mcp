"""With a named background, the analyzed size is the step's genes of that organism.

The site's plugins test only those genes: ``EnrichmentPluginUtil.getOrgSpecificIdSql``
in ApiCommonWebsite joins the step's ids to ``GeneAttributes`` where the organism is
the form's ``organism`` value.
"""

from __future__ import annotations

import pytest
from veupathdb import JSONObject
from veupathdb.domain.parameters import WDKVocabTerm
from veupathdb.domain.strategy import StepValidation
from veupathdb.wdk import (
    StrategyAPI,
    VEuPathDBClient,
    WDKAnswer,
    WDKEnumParam,
    WDKNumberParam,
    WDKParameter,
    WDKStepAnalysisType,
    WDKStepAnalysisTypeResponse,
)

from veupathdb_mcp.wdk.enrichment import BackgroundSource, EnrichmentService, service

FALCIPARUM = "Plasmodium falciparum 3D7"
VIVAX = "Plasmodium vivax P01"


def _transcript(gene: str, transcript: str, organism: str) -> JSONObject:
    return {
        "id": [{"name": "source_id", "value": transcript}],
        "attributes": {"gene_source_id": gene, "organism": f"<i>{organism}</i>"},
    }


_STEP_ANSWER: JSONObject = {
    "meta": {"totalCount": 4, "displayTotalCount": 3, "recordClassName": "transcript"},
    "records": [
        _transcript("PF3D7_0100100", "PF3D7_0100100.1", FALCIPARUM),
        _transcript("PF3D7_0100100", "PF3D7_0100100.2", FALCIPARUM),
        _transcript("PF3D7_0100200", "PF3D7_0100200.1", FALCIPARUM),
        _transcript("PVP01_0100100", "PVP01_0100100.1", VIVAX),
    ],
}


class _Site:
    def __init__(self) -> None:
        self.read: list[tuple[list[str] | None, dict[str, int] | None]] = []
        self.counted = 0

    async def get_step_count(self, step_id: int, user_id: str | None = None) -> int:
        del step_id, user_id
        self.counted += 1
        return 3

    async def get_step_records(
        self,
        step_id: int,
        attributes: list[str] | None = None,
        pagination: dict[str, int] | None = None,
    ) -> WDKAnswer:
        del step_id
        self.read.append((attributes, pagination))
        return WDKAnswer.model_validate(_STEP_ANSWER)

    async def list_step_analyses(
        self, step_id: int, user_id: str | None = None
    ) -> list[object]:
        del step_id, user_id
        return []

    async def get_analysis_type(
        self, step_id: int, analysis_type: str, user_id: str | None = None
    ) -> WDKStepAnalysisTypeResponse:
        del step_id, user_id
        params: list[WDKParameter] = [
            WDKEnumParam(
                name="organism",
                type="single-pick-vocabulary",
                initial_display_value=FALCIPARUM,
                vocabulary=[
                    WDKVocabTerm.model_validate([o, o, None])
                    for o in (FALCIPARUM, VIVAX)
                ],
            ),
            WDKNumberParam(name="pValueCutoff", initial_display_value="0.05"),
        ]
        return WDKStepAnalysisTypeResponse(
            search_data=WDKStepAnalysisType(
                name=analysis_type, display_name=analysis_type, parameters=params
            ),
            validation=StepValidation(level="DISPLAYABLE", is_valid=True),
        )

    async def run_step_analysis(
        self,
        *,
        step_id: int,
        analysis_type: str,
        parameters: JSONObject,
    ) -> JSONObject:
        del step_id, analysis_type, parameters
        return {"resultData": [], "pvalueCutoff": "0.05"}


def _install(monkeypatch: pytest.MonkeyPatch) -> _Site:
    site = _Site()
    api = StrategyAPI(VEuPathDBClient("https://example.invalid/service"), "1")
    for name in (
        "get_step_count",
        "get_step_records",
        "list_step_analyses",
        "get_analysis_type",
        "run_step_analysis",
    ):
        monkeypatch.setattr(api, name, getattr(site, name))
    monkeypatch.setattr(service, "get_strategy_api", lambda site_id: api)
    return site


@pytest.mark.asyncio
async def test_a_named_organism_counts_its_genes_once_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = _install(monkeypatch)

    results, errors = await EnrichmentService(
        BackgroundSource(organism=FALCIPARUM)
    ).run_batch(site_id="plasmodb", analysis_types=["pathway"], step_id=7)

    assert (errors, [r.total_genes_analyzed for r in results]) == ([], [2])
    assert site.read == [
        (["gene_source_id", "organism"], {"offset": 0, "numRecords": -1})
    ]
    assert site.counted == 0


@pytest.mark.asyncio
async def test_the_other_organism_counts_its_own_genes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch)

    results, _ = await EnrichmentService(BackgroundSource(organism=VIVAX)).run_batch(
        site_id="plasmodb", analysis_types=["pathway"], step_id=7
    )

    assert [r.total_genes_analyzed for r in results] == [1]


@pytest.mark.asyncio
async def test_a_named_organism_is_counted_by_the_term_the_analysis_sends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch)

    results, _ = await EnrichmentService(
        BackgroundSource(organism="plasmodium vivax p01")
    ).run_batch(site_id="plasmodb", analysis_types=["pathway"], step_id=7)

    assert [r.total_genes_analyzed for r in results] == [1]
