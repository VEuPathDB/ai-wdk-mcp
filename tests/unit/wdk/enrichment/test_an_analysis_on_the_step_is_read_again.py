"""A complete analysis of the same type and values on the step is read again.

``GET /users/{id}/steps/{id}/analyses`` lists a step's analyses by id
(``StepAnalysisInstanceService.getStepAnalysisInstanceList``), and
``GET .../analyses/{id}`` reads one with its analysis name, stable parameter values
and status (``getStepAnalysisInstance``). The display name decides nothing.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from veupathdb import JSONObject
from veupathdb.domain.parameters import WDKVocabTerm
from veupathdb.domain.strategy import StepValidation
from veupathdb.errors import WDKError
from veupathdb.wdk import (
    StrategyAPI,
    VEuPathDBClient,
    WDKEnumParam,
    WDKNumberParam,
    WDKParameter,
    WDKStepAnalysisConfig,
    WDKStepAnalysisType,
    WDKStepAnalysisTypeResponse,
)

from veupathdb_mcp.wdk.enrichment import EnrichmentService, service

FALCIPARUM = "Plasmodium falciparum 3D7"
_UNREADABLE = "the analysis is not readable"
SENT = {
    "organism": FALCIPARUM,
    "pValueCutoff": "0.05",
    "goAssociationsOntologies": "Biological Process",
}

_ROW: JSONObject = {
    "goId": "GO:0006508",
    "goTerm": "proteolysis",
    "bgdGenes": "217",
    "resultGenes": "7",
    "percentInResult": "3.2",
    "foldEnrich": "20.65",
    "oddsRatio": "30.1",
    "pValue": "1e-40",
    "benjamini": "1e-38",
    "bonferroni": "1e-37",
}


@dataclass(frozen=True)
class _Listed:
    analysis_id: int
    display_name: str


def _held(
    analysis_id: int,
    *,
    analysis_name: str = "go-enrichment",
    parameters: dict[str, str] = SENT,
    status: str = "COMPLETE",
) -> WDKStepAnalysisConfig:
    return WDKStepAnalysisConfig.model_validate(
        {
            "analysisId": analysis_id,
            "stepId": 7,
            "analysisName": analysis_name,
            "displayName": "Gene Ontology Enrichment",
            "parameters": parameters,
            "status": status,
        }
    )


class _Step:
    def __init__(
        self, held: list[WDKStepAnalysisConfig], unreadable: dict[int, int]
    ) -> None:
        self.held = {h.analysis_id: h for h in held}
        self.unreadable = unreadable
        self.listed = 0
        self.ran: list[JSONObject] = []
        self.read: list[int] = []

    async def get_step_count(self, step_id: int, user_id: str | None = None) -> int:
        del step_id, user_id
        return 46

    async def list_step_analyses(
        self, step_id: int, user_id: str | None = None
    ) -> list[_Listed]:
        del step_id, user_id
        self.listed += 1
        return [
            _Listed(analysis_id=h.analysis_id, display_name=h.display_name)
            for h in self.held.values()
        ]

    async def get_step_analysis(
        self, step_id: int, analysis_id: int, user_id: str | None = None
    ) -> WDKStepAnalysisConfig:
        del step_id, user_id
        if analysis_id in self.unreadable:
            raise WDKError(_UNREADABLE, self.unreadable[analysis_id])
        return self.held[analysis_id]

    async def get_analysis_result(
        self, step_id: int, analysis_id: int, user_id: str | None = None
    ) -> JSONObject:
        del step_id, user_id
        self.read.append(analysis_id)
        return {"resultData": [_ROW], "pvalueCutoff": "0.05"}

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
                    WDKVocabTerm.model_validate([FALCIPARUM, FALCIPARUM, None])
                ],
            ),
            WDKNumberParam(name="pValueCutoff", initial_display_value="0.05"),
            WDKEnumParam(
                name="goAssociationsOntologies",
                type="single-pick-vocabulary",
                initial_display_value="Biological Process",
            ),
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
        del step_id, analysis_type
        self.ran.append(parameters)
        return {"resultData": [_ROW], "pvalueCutoff": "0.05"}


def _install(
    monkeypatch: pytest.MonkeyPatch,
    held: list[WDKStepAnalysisConfig],
    unreadable: dict[int, int] | None = None,
) -> _Step:
    step = _Step(held, unreadable or {})
    api = StrategyAPI(VEuPathDBClient("https://example.invalid/service"), "1")
    for name in (
        "get_step_count",
        "list_step_analyses",
        "get_step_analysis",
        "get_analysis_result",
        "get_analysis_type",
        "run_step_analysis",
    ):
        monkeypatch.setattr(api, name, getattr(step, name))
    monkeypatch.setattr(service, "get_strategy_api", lambda site_id: api)
    return step


async def _enrich() -> list[str]:
    results, errors = await EnrichmentService().run_batch(
        site_id="plasmodb", analysis_types=["go_process"], step_id=7
    )
    assert errors == []
    return [t.term_id for r in results for t in r.terms]


@pytest.mark.asyncio
async def test_a_complete_analysis_of_the_same_values_is_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    step = _install(
        monkeypatch, [_held(11, analysis_name="pathway-enrichment"), _held(12)]
    )

    terms = await _enrich()

    assert (terms, step.listed, step.read, step.ran) == (["GO:0006508"], 1, [12], [])


@pytest.mark.asyncio
async def test_an_analysis_of_other_values_runs_anew(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = {**SENT, "goAssociationsOntologies": "Molecular Function"}
    step = _install(monkeypatch, [_held(12, parameters=other)])

    terms = await _enrich()

    assert (terms, step.read, step.ran) == (["GO:0006508"], [], [SENT])


@pytest.mark.asyncio
async def test_an_analysis_the_step_outdated_runs_anew(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    step = _install(monkeypatch, [_held(12, status="OUT_OF_DATE")])

    await _enrich()

    assert (step.read, step.ran) == ([], [SENT])


@pytest.mark.asyncio
async def test_a_complete_analysis_of_another_plugin_runs_anew(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    step = _install(monkeypatch, [_held(12, analysis_name="pathway-enrichment")])

    await _enrich()

    assert (step.read, step.ran) == ([], [SENT])


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 500])
async def test_an_unreadable_analysis_is_passed_over(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    step = _install(monkeypatch, [_held(11), _held(12)], unreadable={11: status})

    terms = await _enrich()

    assert (terms, step.read, step.ran) == (["GO:0006508"], [12], [])


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 500])
async def test_a_step_whose_only_analysis_is_unreadable_runs_anew(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    step = _install(monkeypatch, [_held(12)], unreadable={12: status})

    terms = await _enrich()

    assert (terms, step.read, step.ran) == (["GO:0006508"], [], [SENT])
