"""A complete analysis this service named on the step is read again, not added again.

``GET /users/{id}/steps/{id}/analyses`` lists a step's analyses by id and display
name (WDK ``StepAnalysisInstanceService.getStepAnalysisInstanceList``), and the name
states every value the service sets.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from veupathdb import JSONObject
from veupathdb.domain.parameters import WDKVocabTerm
from veupathdb.domain.strategy import StepValidation
from veupathdb.wdk import (
    StrategyAPI,
    VEuPathDBClient,
    WDKEnumParam,
    WDKNumberParam,
    WDKParameter,
    WDKStepAnalysisType,
    WDKStepAnalysisTypeResponse,
)

from veupathdb_mcp.wdk.enrichment import EnrichmentService, service

FALCIPARUM = "Plasmodium falciparum 3D7"
NAMED = f"GO enrichment, biological process ({FALCIPARUM})"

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


class _Step:
    def __init__(self, held: dict[int, tuple[str, str]]) -> None:
        self.held = held
        self.listed = 0
        self.ran: list[str] = []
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
            _Listed(analysis_id=key, display_name=name)
            for key, (name, _) in self.held.items()
        ]

    async def get_analysis_status(
        self, step_id: int, analysis_id: int, user_id: str | None = None
    ) -> str:
        del step_id, user_id
        return self.held[analysis_id][1]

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
        custom_name: str,
    ) -> JSONObject:
        del step_id, analysis_type, parameters
        self.ran.append(custom_name)
        return {"resultData": [_ROW], "pvalueCutoff": "0.05"}


def _install(
    monkeypatch: pytest.MonkeyPatch, held: dict[int, tuple[str, str]]
) -> _Step:
    step = _Step(held)
    api = StrategyAPI(VEuPathDBClient("https://example.invalid/service"), "1")
    for name in (
        "get_step_count",
        "list_step_analyses",
        "get_analysis_status",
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
async def test_a_complete_analysis_of_the_same_name_is_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    step = _install(
        monkeypatch, {11: ("GO Enrichment", "COMPLETE"), 12: (NAMED, "COMPLETE")}
    )

    terms = await _enrich()

    assert (terms, step.listed, step.read, step.ran) == (["GO:0006508"], 1, [12], [])


@pytest.mark.asyncio
async def test_a_new_analysis_carries_the_name_it_is_found_by(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    step = _install(monkeypatch, {11: ("GO Enrichment", "COMPLETE")})

    terms = await _enrich()

    assert (terms, step.read, step.ran) == (["GO:0006508"], [], [NAMED])


@pytest.mark.asyncio
async def test_an_analysis_the_step_outdated_runs_anew(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    step = _install(monkeypatch, {12: (NAMED, "OUT_OF_DATE")})

    await _enrich()

    assert (step.read, step.ran) == ([], [NAMED])
