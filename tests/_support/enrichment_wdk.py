"""The WDK calls the enrichment machinery makes, answered from recorded rows."""

from __future__ import annotations

import pytest
from tests._support.listed_searches import list_searches
from veupathdb import JSONObject
from veupathdb.domain.strategy import StepValidation
from veupathdb.errors import WDKError
from veupathdb.wdk import (
    NewStepSpec,
    WDKAnswer,
    WDKDatasetConfigIdList,
    WDKEnumParam,
    WDKIdentifier,
    WDKNumberParam,
    WDKParameter,
    WDKStepAnalysisType,
    WDKStepAnalysisTypeResponse,
    WDKStepTree,
)

from veupathdb_mcp.wdk import gene_set_steps
from veupathdb_mcp.wdk.enrichment import service

GENE_SEARCHES = {"transcript": ["GeneByLocusTag"]}

_ANALYSIS_FAILED = "the analysis plugin refused"

ORGANISM = "Plasmodium falciparum 3D7"

_SHARED_STATS: JSONObject = {
    "bgdGenes": "120",
    "resultGenes": "3",
    "percentInResult": "12.5",
    "foldEnrich": "3.48",
    "oddsRatio": "4.12",
    "pValue": "0.0001",
    "benjamini": "0.002",
    "bonferroni": "0.005",
}

GO_ROW: JSONObject = {
    "goId": "GO:0004672",
    "goTerm": "protein kinase activity",
    **_SHARED_STATS,
}
PATHWAY_ROW: JSONObject = {
    "pathwayId": "kegg_pfa00010",
    "pathwayName": "Glycolysis / Gluconeogenesis",
    **_SHARED_STATS,
}
WORD_ROW: JSONObject = {
    "word": "kinase",
    "pathwayName": "protein kinase, putative",
    **_SHARED_STATS,
}


def _form(analysis_name: str) -> list[WDKParameter]:
    """The parameters an enrichment analysis form offers, with its defaults."""
    params: list[WDKParameter] = [
        WDKEnumParam(
            name="organism",
            type="single-pick-vocabulary",
            initial_display_value=ORGANISM,
        ),
        WDKNumberParam(name="pValueCutoff", initial_display_value="0.05"),
    ]
    if analysis_name == "go-enrichment":
        params.append(
            WDKEnumParam(
                name="goAssociationsOntologies",
                type="single-pick-vocabulary",
                initial_display_value="Biological Process",
            )
        )
    return params


class FakeStrategyAPI:
    """Answers the WDK calls the shared enrichment machinery makes, named in order."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.rows: dict[str, list[JSONObject]] = {}
        self.failing: set[str] = set()
        self.refusals: dict[str, str] = {}
        self.datasets: list[list[str]] = []
        self.steps: list[tuple[NewStepSpec, str]] = []
        self.strategies: list[int] = []
        self.strategy_names: list[str] = []
        self.deleted: list[int] = []
        self.analyses: list[tuple[str, JSONObject]] = []

    async def create_dataset(self, config: WDKDatasetConfigIdList) -> int:
        self.calls.append("create_dataset")
        self.datasets.append(list(config.source_content.ids))
        return 4242

    async def create_step(self, spec: NewStepSpec, record_type: str) -> WDKIdentifier:
        self.calls.append("create_step")
        self.steps.append((spec, record_type))
        return WDKIdentifier(id=101)

    async def create_strategy(
        self,
        *,
        step_tree: WDKStepTree,
        name: str,
        description: str | None = None,
        is_internal: bool = False,
    ) -> WDKIdentifier:
        del step_tree, description, is_internal
        self.calls.append("create_strategy")
        self.strategy_names.append(name)
        self.strategies.append(202)
        return WDKIdentifier(id=202)

    async def delete_strategy(self, strategy_id: int) -> None:
        self.calls.append("delete_strategy")
        self.deleted.append(strategy_id)

    async def get_step_count(self, step_id: int, user_id: str | None = None) -> int:
        """The step holds the temporary dataset, so its count is the list's."""
        del step_id, user_id
        self.calls.append("get_step_count")
        return len(self.datasets[-1]) if self.datasets else 0

    async def get_step_records(
        self,
        step_id: int,
        attributes: list[str] | None = None,
        pagination: dict[str, int] | None = None,
    ) -> WDKAnswer:
        """The step holds the temporary dataset's genes, each of one organism."""
        del step_id, attributes, pagination
        self.calls.append("get_step_records")
        genes = self.datasets[-1] if self.datasets else []
        return WDKAnswer.model_validate(
            {
                "meta": {"totalCount": len(genes)},
                "records": [
                    {
                        "attributes": {
                            "gene_source_id": g,
                            "organism": f"<i>{ORGANISM}</i>",
                        }
                    }
                    for g in genes
                ],
            }
        )

    async def list_step_analyses(self, step_id: int) -> list[object]:
        del step_id
        self.calls.append("list_step_analyses")
        return []

    async def get_analysis_type(
        self, step_id: int, analysis_type: str
    ) -> WDKStepAnalysisTypeResponse:
        del step_id
        self.calls.append("get_analysis_type")
        return WDKStepAnalysisTypeResponse(
            search_data=WDKStepAnalysisType(
                name=analysis_type,
                display_name=analysis_type,
                parameters=_form(analysis_type),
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
        del step_id
        self.calls.append("run_step_analysis")
        self.analyses.append((analysis_type, dict(parameters)))
        if analysis_type in self.refusals:
            raise WDKError(self.refusals[analysis_type], status=422)
        if analysis_type in self.failing:
            raise WDKError(_ANALYSIS_FAILED, status=500)
        return {
            "resultData": self.rows.get(analysis_type, []),
            "downloadPath": "/download",
            "pvalueCutoff": "0.05",
        }


@pytest.fixture
def wdk(monkeypatch: pytest.MonkeyPatch) -> FakeStrategyAPI:
    """A site whose WDK calls this fake answers."""
    api = FakeStrategyAPI()
    list_searches(monkeypatch, GENE_SEARCHES)
    monkeypatch.setattr(service, "get_strategy_api", lambda site_id: api)
    monkeypatch.setattr(gene_set_steps, "get_strategy_api", lambda site_id: api)
    return api
