"""Every parameter shape and refusal the library writes names a parameter by its
shown name, with no trailing colon."""

from __future__ import annotations

import pytest
from pydantic import JsonValue
from tests._support.filter_reads import FilterReadsDouble
from veupathdb.domain import SearchContext
from veupathdb.domain.parameters import (
    ParamGraph,
    SinglePickValue,
    VocabularyEntryError,
    entries_or_refusal,
    flatten_vocab,
)
from veupathdb.testing import NEEDS_QA_RECORDING, needs_qa_recording
from veupathdb.testing.wdk_fixtures import load_recorded
from veupathdb.wdk import (
    WDKEnumParam,
    WDKFilterParam,
    WDKParameter,
    WDKSearch,
    WDKSearchResponse,
    WDKStringParam,
)

from veupathdb_mcp.catalog import (
    DecisionRequest,
    DecisionResponse,
    MovedParentError,
    ResolveContext,
    ordered_refusal,
    read_under_parents,
    resolve_params_with_intent,
    use_decisions_transport,
)
from veupathdb_mcp.catalog.facet_ranges import TooFewSelectedError
from veupathdb_mcp.catalog.param_formatting import format_typed_param
from veupathdb_mcp.catalog.param_intent import ParamIntent
from veupathdb_mcp.catalog.param_phyletic import PhyleticListError
from veupathdb_mcp.catalog.param_specs_formatting import (
    build_param_specs,
    build_stated_param_specs,
)

from .conftest import vocab_terms

_SITE = ResolveContext(site_id="plasmodb")
_ORTHOLOGS = "search_genes_by_ortholog_pattern"


def _asked() -> list[DecisionRequest]:
    sent: list[DecisionRequest] = []

    async def send(request: DecisionRequest) -> DecisionResponse | None:
        sent.append(request)
        return None

    use_decisions_transport(send)
    return sent


def _channel(*terms: str) -> WDKEnumParam:
    return WDKEnumParam(
        name="channel",
        display_name="Channel :",
        type="single-pick-vocabulary",
        vocabulary=vocab_terms(*((term, term) for term in terms)),
    )


def test_the_parameter_info_names_the_shown_name() -> None:
    param = WDKStringParam(
        name="proteinCodingOnly", display_name="Protein Coding Only:"
    )

    info = format_typed_param(param, ParamGraph.of([param]), organism=False)

    assert info.display_name == "Protein Coding Only"


def test_both_spec_shapes_name_the_shown_name() -> None:
    search = WDKSearch(
        url_segment="GenesByTaxon",
        parameters=[
            WDKStringParam(
                name="proteinCodingOnly", display_name="Protein Coding Only:"
            )
        ],
    )

    [stated] = build_stated_param_specs(search)
    [spec] = build_param_specs(search)

    assert stated.display_name == "Protein Coding Only"
    assert spec.display_name == "Protein Coding Only"


def test_a_filter_that_selects_too_few_names_the_shown_name() -> None:
    samples = WDKFilterParam(
        name="samples", display_name="Protein Coding Only:", min_selected_count=5
    )

    detail = TooFewSelectedError(samples, 2).detail

    assert "samples (Protein Coding Only) selects 2" in str(detail)


async def test_an_ordered_refusal_asks_under_the_shown_name() -> None:
    sent = _asked()
    channel = _channel("red channel", "green channel")
    with pytest.raises(VocabularyEntryError) as refused:
        entries_or_refusal(
            channel.name, flatten_vocab(channel.vocabulary), ["blue channel"]
        )

    await ordered_refusal(refused.value, [channel], _SITE)

    [request] = sent
    assert "Parameter: Channel." in request.input


async def test_a_held_value_under_a_moved_parent_asks_under_the_shown_name() -> None:
    sent = _asked()
    organism = WDKEnumParam(
        name="organism",
        display_name="Organism",
        type="single-pick-vocabulary",
        vocabulary=vocab_terms(("pf", "pf"), ("pv", "pv")),
        dependent_params=["channel"],
    )

    async def fetch_at(context: dict[str, str]) -> list[WDKParameter]:
        moved = context.get("organism") == "pv"
        terms = ("green channel", "blue channel") if moved else ("red channel",)
        return [organism, _channel(*terms)]

    stated: dict[str, JsonValue] = {"organism": "pv"}
    with pytest.raises(MovedParentError):
        await read_under_parents(
            fetch_at,
            stated,
            FilterReadsDouble(),
            about=_SITE,
            bound={
                "organism": SinglePickValue(value="pf"),
                "channel": SinglePickValue(value="red channel"),
            },
        )

    assert any("Parameter: Channel." in request.input for request in sent)


def _ortholog_declarations() -> list[WDKParameter]:
    search = WDKSearchResponse.model_validate(load_recorded(_ORTHOLOGS).json_body())
    return [
        p.model_copy(update={"display_name": "Included Species:"})
        if p.name == "included_species"
        else p
        for p in search.search_data.parameters or []
    ]


@pytest.mark.skipif(
    needs_qa_recording(f"wdk/{_ORTHOLOGS}.json"), reason=NEEDS_QA_RECORDING
)
async def test_a_phyletic_refusal_asks_under_the_shown_name() -> None:
    sent = _asked()
    declarations = _ortholog_declarations()

    async def fetch_at(context: dict[str, str]) -> list[WDKParameter]:
        del context
        return declarations

    with pytest.raises(PhyleticListError):
        await resolve_params_with_intent(
            fetch_at=fetch_at,
            filter_reads=FilterReadsDouble(),
            intent=ParamIntent(),
            search=SearchContext("plasmodb", "transcript", "GenesByOrthologPattern"),
            stated={"included_species": "Pf3D7"},
            about=ResolveContext(site_id="orthomcl"),
        )

    [request] = sent
    assert "Parameter: Included Species." in request.input
